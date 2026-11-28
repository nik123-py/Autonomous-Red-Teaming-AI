"""Behaviour-cloning pre-training for A3 (and A4).

Two stages, in this order:

  1. `behaviour_clone` -- supervised cross-entropy on the expert's (observation, action)
     pairs, training the shared body and the POLICY head only.
  2. `warm_start_value` -- regression of the VALUE head onto the demonstrations'
     discounted returns-to-go, with the body frozen.

Why stage 2 exists, measured rather than assumed. With behaviour cloning alone the
cloned policy scores 100% at evaluation step 0 (return +144.5 over 48.6 steps, against
the expert's +145.5 over 47.8) and then COLLAPSES to 10% within 10,000 steps of PPO
fine-tuning. The cause is structural, not a bug: PPO starts with an expert actor and a
randomly initialised critic, so its first advantage estimates are nonsense of large
magnitude, and the resulting policy-gradient steps destroy exactly the behaviour that
was cloned. Warming the critic on returns the demonstrations already contain removes
that mismatch, and it introduces no knowledge the demonstrations did not already carry.

The body is frozen during stage 2 so that fitting the critic cannot undo the clone --
the failure this stage is meant to prevent.
"""

from __future__ import annotations

from typing import Any, Dict

import numpy as np
import torch
import torch.nn as nn


def behaviour_clone(ppo, demos: Dict[str, Any], knowledge: Dict[str, Any],
                    seed: int) -> Dict[str, float]:
    obs = torch.as_tensor(demos["obs"], dtype=torch.float32, device=ppo.device)
    act = torch.as_tensor(demos["actions"], dtype=torch.long, device=ppo.device)
    if len(obs) == 0:
        return {"bc_final_loss": float("nan"), "bc_accuracy": float("nan"), "bc_epochs": 0}

    epochs = int(knowledge.get("bc_epochs", 30))
    batch = int(knowledge.get("bc_batch_size", 256))
    lr = float(knowledge.get("bc_learning_rate", 3e-4))

    # Policy parameters only: body + policy head, not the value head.
    params = list(ppo.net.body.parameters()) + list(ppo.net.pi.parameters())
    opt = torch.optim.Adam(params, lr=lr)
    lossf = nn.CrossEntropyLoss()

    g = torch.Generator().manual_seed(seed)
    n = len(obs)
    last_loss = float("nan")
    for _ in range(epochs):
        perm = torch.randperm(n, generator=g).to(ppo.device)
        for s in range(0, n, batch):
            b = perm[s:s + batch]
            logits, _ = ppo.net.forward(obs[b])
            loss = lossf(logits, act[b])
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(params, ppo.max_grad_norm)
            opt.step()
            last_loss = float(loss.item())

    with torch.no_grad():
        logits, _ = ppo.net.forward(obs)
        acc = float((logits.argmax(-1) == act).float().mean().item())
    info = {"bc_final_loss": last_loss, "bc_accuracy": acc, "bc_epochs": epochs}
    info.update(warm_start_value(ppo, demos, knowledge, seed))
    return info


def warm_start_value(ppo, demos: Dict[str, Any], knowledge: Dict[str, Any],
                     seed: int) -> Dict[str, float]:
    """Fit the value head to the demonstrations' discounted returns-to-go.

    Only the critic trunk and head move, so this cannot damage the cloned policy. Returns
    the explained variance of the fit, which is the diagnostic worth watching -- a
    value near 0 means the critic is still effectively uninformed and the collapse this
    stage prevents should be expected to reappear.
    """
    rtg = demos.get("returns_to_go")
    epochs = int(knowledge.get("value_warmup_epochs", 100))
    if rtg is None or len(rtg) == 0 or epochs <= 0:
        return {"value_warmup_epochs": 0, "value_explained_variance": float("nan")}

    # Start the critic trunk from the behaviour-cloned actor trunk. Fitted from random
    # initialisation on a few thousand demonstration steps the critic only ever learns
    # the mean return (explained variance ~0.00 even at 600 epochs); starting from the
    # representation BC has already built from the SAME data gets it to ~0.3. The two
    # trunks are separate parameters, so this is a copy, not sharing -- PPO moves them
    # independently afterwards and the critic still cannot touch the policy.
    ppo.net.vbody.load_state_dict(ppo.net.body.state_dict())

    obs = torch.as_tensor(demos["obs"], dtype=torch.float32, device=ppo.device)
    # Seed PPO's running return statistics from the demonstrations and fit the critic on
    # the same standardised scale it will be trained on afterwards. Without this the
    # head would have to travel from ~0 to ~124 at the Adam step size, which it cannot
    # do in a few hundred updates -- see RunningMeanStd in ppo.py.
    rtg_np = np.asarray(rtg, dtype=np.float64)
    ppo.ret_rms.update(rtg_np)
    y = torch.as_tensor(ppo.ret_rms.normalize(rtg_np), dtype=torch.float32,
                        device=ppo.device)
    batch = int(knowledge.get("bc_batch_size", 256))
    lr = float(knowledge.get("bc_learning_rate", 3e-4))

    # Separate trunks (see ActorCritic), so the whole critic can be fitted here
    # without any risk of disturbing the cloned policy.
    params = list(ppo.net.vbody.parameters()) + list(ppo.net.v.parameters())
    opt = torch.optim.Adam(params, lr=lr)
    g = torch.Generator().manual_seed(seed + 1)
    n = len(obs)
    for _ in range(epochs):
        perm = torch.randperm(n, generator=g).to(ppo.device)
        for s in range(0, n, batch):
            b = perm[s:s + batch]
            pred = ppo.net.value_only(obs[b])
            loss = nn.functional.mse_loss(pred, y[b])
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(params, ppo.max_grad_norm)
            opt.step()

    with torch.no_grad():
        pred = ppo.net.value_only(obs)
        resid = float(torch.var(y - pred).item())
        total = float(torch.var(y).item())
    del rtg_np
    ev = 1.0 - resid / total if total > 0 else float("nan")
    return {"value_warmup_epochs": epochs, "value_explained_variance": float(ev)}
