"""A3's scripted expert attacker, following the NIST SP 800-115 stage order.

Stages, in the order SP 800-115 lays out for a technical security assessment:

    discover -> scan -> exploit -> escalate -> pivot -> reach the target

Concretely, at each step the expert picks the first applicable action in this order:

  1. PrivilegeEscalation on a compromised host that is not yet root   (escalate)
  2. SubnetScan from a compromised host not yet used to pivot          (pivot/discover)
  3. ServiceScan on a reachable host whose services are unknown        (scan)
  4. Exploit a scanned, reachable, uncompromised host                  (exploit)
  5. OSScan / ProcessScan to break a tie, then any unmasked action     (fallback)

It is a RULE-BASED reference, not an oracle: it reads only the agent's observation, so
on a partially observed network it can fail, and its own success rate is measured and
logged rather than assumed (guide section 4 and pitfall checklist item 10).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from nasim.envs.host_vector import HostVector


class ScriptedExpert:
    """Rule-based attacker following the NIST SP 800-115 stage order.

    discover -> scan -> exploit -> escalate -> pivot -> reach the target

    It is knowledgeable but not clairvoyant. It reads only the agent's belief (an
    accumulation of returned observations) plus the ACTION SPACE metadata, which every
    arm has: each NASim Exploit declares the service and OS it needs, and each
    PrivilegeEscalation the process and OS. So the expert scans a host, then picks the
    action whose requirement matches what the scan revealed, instead of guessing.

    Two things learned from NASim while building this, both recorded in README.md:

    * `goal_reached` is "all sensitive hosts COMPROMISED", not "escalated to root". So
      exploiting new hosts and pivoting to new subnets matter; privilege escalation is
      only worth doing opportunistically, and is ranked below pivoting here.
    * Every action needs an attempt cap. The first version of this expert escalated on
      the entry host forever: the rule fired, failed (no matching process), and fired
      again, so the expert never pivoted and scored 0% success. Exploits are also
      stochastic (p = 0.6-0.9), so a cap of 1 is too strict and a cap of none loops.
    """

    SCAN_TYPES = ("ServiceScan", "OSScan", "SubnetScan", "ProcessScan")
    MAX_ATTEMPTS = 3        # per (action, host): enough for a p=0.6 exploit, not a loop

    def __init__(self, env):
        self.n_actions = int(env.action_space.n)
        space = env.action_space
        addr_space = list(env.unwrapped.scenario.address_space)
        self.row_of = {a: i for i, a in enumerate(addr_space)}

        self.act_type, self.act_row = [], []
        self.act_service, self.act_os, self.act_process = [], [], []
        for i in range(self.n_actions):
            a = space.get_action(i)
            self.act_type.append(type(a).__name__)
            self.act_row.append(self.row_of[a.target])
            self.act_service.append(getattr(a, "service", None))
            self.act_os.append(getattr(a, "os", None))
            self.act_process.append(getattr(a, "process", None))

        hv = HostVector
        self.i_compromised = hv._compromised_idx
        self.i_reachable = hv._reachable_idx
        self.i_discovered = hv._discovered_idx
        self.i_access = hv._access_idx
        self.svc_idx = {k: hv._service_start_idx + v for k, v in hv.service_idx_map.items()}
        self.os_idx = {k: hv._os_start_idx + v for k, v in hv.os_idx_map.items()}
        self.proc_idx = {k: hv._process_start_idx + v for k, v in hv.process_idx_map.items()}
        self.reset()

    def reset(self) -> None:
        self._attempts: Dict[int, int] = {}
        self._service_scanned: set = set()
        self._os_scanned: set = set()
        self._proc_scanned: set = set()
        self._subnet_scanned: set = set()

    # -- helpers ---------------------------------------------------------------
    def _usable(self, action: int) -> bool:
        return self._attempts.get(action, 0) < self.MAX_ATTEMPTS

    def _take(self, action: int) -> int:
        self._attempts[action] = self._attempts.get(action, 0) + 1
        return int(action)

    def _of(self, kind: str, row: int) -> List[int]:
        return [i for i in range(self.n_actions)
                if self.act_type[i] == kind and self.act_row[i] == row and self._usable(i)]

    def _matches(self, i: int, host_row) -> bool:
        """Does this action's declared requirement match what the scans revealed?"""
        svc = self.act_service[i]
        if svc is not None and host_row[self.svc_idx[svc]] <= 0:
            return False
        osr = self.act_os[i]
        if osr is not None and host_row[self.os_idx[osr]] <= 0:
            return False
        proc = self.act_process[i]
        if proc is not None and host_row[self.proc_idx[proc]] <= 0:
            return False
        return True

    # -- policy ----------------------------------------------------------------
    def act(self, obs_2d, rng) -> int:
        obs = np.asarray(obs_2d)
        hosts = obs[:-1]
        n_hosts = hosts.shape[0]
        known = [r for r in range(n_hosts)
                 if hosts[r][self.i_reachable] > 0 or hosts[r][self.i_discovered] > 0]
        reachable = [r for r in known if hosts[r][self.i_reachable] > 0]
        owned = [r for r in known if hosts[r][self.i_compromised] > 0]

        # 1. scan services on a reachable host we have not service-scanned
        for r in reachable:
            if r not in self._service_scanned:
                c = self._of("ServiceScan", r)
                if c:
                    self._service_scanned.add(r)
                    return self._take(rng.choice(c))

        # 2. scan the OS, since most exploits are OS-specific
        for r in reachable:
            if r not in self._os_scanned:
                c = self._of("OSScan", r)
                if c:
                    self._os_scanned.add(r)
                    return self._take(rng.choice(c))

        # 3. exploit a reachable, uncompromised host with a MATCHING exploit
        for r in reachable:
            if hosts[r][self.i_compromised] > 0:
                continue
            c = [i for i in self._of("Exploit", r) if self._matches(i, hosts[r])]
            if c:
                return self._take(rng.choice(c))

        # 4. pivot: scan the subnet from a host we own, to discover new hosts
        for r in owned:
            if r not in self._subnet_scanned:
                c = self._of("SubnetScan", r)
                if c:
                    self._subnet_scanned.add(r)
                    return self._take(rng.choice(c))

        # 5. escalate opportunistically: process scan, then a MATCHING privesc
        for r in owned:
            if hosts[r][self.i_access] >= 2:
                continue
            if r not in self._proc_scanned:
                c = self._of("ProcessScan", r)
                if c:
                    self._proc_scanned.add(r)
                    return self._take(rng.choice(c))
            c = [i for i in self._of("PrivilegeEscalation", r) if self._matches(i, hosts[r])]
            if c:
                return self._take(rng.choice(c))

        # 6. no matching exploit known: try any remaining exploit on a reachable host
        for r in reachable:
            if hosts[r][self.i_compromised] > 0:
                continue
            c = self._of("Exploit", r)
            if c:
                return self._take(rng.choice(c))

        # 7. fallback: any action left on a known host, else anything
        c = [i for i in range(self.n_actions) if self.act_row[i] in known and self._usable(i)]
        if c:
            return self._take(rng.choice(c))
        return int(rng.integers(self.n_actions))


def collect_demonstrations(cfg: Dict[str, Any], n_episodes: int, seed: int,
                           max_steps: int) -> Dict[str, Any]:
    """Run the expert and save (obs, action) pairs plus its own measured performance.

    The dataset is generated ONCE per (scenario, seed-of-dataset) and written to disk so
    that every training seed behaviour-clones from identical data (guide section 4).
    """
    from .env_utils import BeliefTracker, flatten_obs, make_env

    env = make_env(cfg, seed)
    expert = ScriptedExpert(env)
    rng = np.random.default_rng(seed)

    obs_buf, act_buf = [], []
    # Per-step rewards are kept so the critic can be warmed up on discounted
    # returns-to-go before PPO starts. See bc_pretrain.warm_start_value.
    rew_buf, ep_bounds = [], []
    successes, lengths, returns = 0, [], []
    demo_env_steps = 0

    belief = BeliefTracker(env.observation_space.shape)
    for ep in range(n_episodes):
        o, _ = env.reset(seed=seed + ep)
        b = belief.reset(o)
        expert.reset()
        ep_ret, steps, done = 0.0, 0, False
        ep_start = len(obs_buf)
        while not done and steps < max_steps:
            a = expert.act(b, rng)
            # Store the BELIEF, not the raw observation: behaviour cloning must learn the
            # same state -> action mapping the PPO policy will later be asked to improve.
            obs_buf.append(flatten_obs(b))
            act_buf.append(a)
            o, r, term, trunc, info = env.step(a)
            b = belief.update(o)
            rew_buf.append(float(r))
            ep_ret += float(r)
            steps += 1
            demo_env_steps += 1
            done = bool(term or trunc)
        ep_bounds.append((ep_start, len(obs_buf)))
        reached = bool(env.unwrapped.goal_reached())
        successes += int(reached)
        returns.append(ep_ret)
        if reached:
            lengths.append(steps)

    # Discounted returns-to-go, computed per episode so the discount never leaks
    # across an episode boundary.
    gamma = float(cfg["agent"]["gamma"])
    rtg = np.zeros(len(rew_buf), dtype=np.float32)
    for lo, hi in ep_bounds:
        acc = 0.0
        for i in range(hi - 1, lo - 1, -1):
            acc = rew_buf[i] + gamma * acc
            rtg[i] = acc

    return {
        "obs": np.asarray(obs_buf, dtype=np.float32),
        "actions": np.asarray(act_buf, dtype=np.int64),
        "returns_to_go": rtg,
        "expert_success_rate": successes / max(1, n_episodes),
        "expert_mean_return": float(np.mean(returns)) if returns else 0.0,
        "expert_mean_len_on_success": float(np.mean(lengths)) if lengths else float("nan"),
        "expert_episodes": n_episodes,
        "demo_env_steps": demo_env_steps,
    }
