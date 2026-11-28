"""Config loading for Objective 1, with the fairness controls enforced in code.

The guide's section 5 is the whole basis of the comparison: everything except the
knowledge component must be identical across arms. Relying on reviewers to notice an
accidental per-arm override is not good enough, so `load_config` REJECTS any arm file
that sets a key outside its own `knowledge:` block.

ONE DOCUMENTED DEVIATION, approved before the tuning stage was run
-----------------------------------------------------------------
Section 5 says the only permitted difference between arms is the knowledge component.
Section 6 says to tune each arm's learning rate and entropy coefficient with an equal
search budget. Those conflict: per-arm tuning means the learning rate differs by arm.

The resolution taken is section 6's, because it is the fairer of the two readings -- a
single shared learning rate silently advantages whichever arm happens to suit it, and a
reviewer cannot tell which. The optimiser settings are therefore tuned per arm, but
confined to an explicit `tuned:` block that may hold NOTHING except the two keys in
`TUNABLE_KEYS`. Anything else in that block is a FairnessViolation, exactly as if it
had been written at the top level. The values are produced by src/tune.py on the
TUNING seeds only and written to configs/tuned/<ARM>_<scenario>.yaml, so what was
selected, and from which seeds, is auditable after the fact.

`shared_fingerprint` consequently excludes the two tunable keys, and
`divergence_report` is what the analysis uses instead: it lists every setting that
differs between two arms, so a reviewer sees the real answer ("learning_rate and
entropy_coef, and nothing else") rather than a hash that has stopped matching.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIGS = ROOT / "configs"
TUNED_DIR = CONFIGS / "tuned"

# Keys an arm config is allowed to define. Anything else belongs to the shared base.
ARM_ALLOWED_TOP_LEVEL = {"arm", "knowledge", "tuned"}

# The ONLY settings a per-arm `tuned:` block may carry (guide section 6).
TUNABLE_KEYS = {"learning_rate", "entropy_coef"}

# Paths the tuning stage may override at run time via $OBJ1_OVERRIDES. Deliberately
# narrow: the optimiser settings being searched, the arm's own knowledge block, and the
# reduced budget a search sweep runs at. Nothing here can change the environment, the
# evaluation protocol or the seed sets.
OVERRIDE_ALLOWED_PREFIXES = (
    "agent.learning_rate",
    "agent.entropy_coef",
    "knowledge.",
    "budget.total_env_steps",
    "budget.eval_every_steps",
)


class FairnessViolation(Exception):
    """Raised when an arm config would change a shared setting."""


def _read_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _check_tuned_block(tuned: Any, who: str) -> Dict[str, Any]:
    """A `tuned:` block may hold the two optimiser keys and nothing else."""
    if tuned is None:
        return {}
    if not isinstance(tuned, dict):
        raise FairnessViolation(f"{who}: `tuned:` must be a mapping, got {type(tuned).__name__}")
    illegal = set(tuned) - TUNABLE_KEYS
    if illegal:
        raise FairnessViolation(
            f"{who}: `tuned:` sets {sorted(illegal)}. A tuned block may only carry "
            f"{sorted(TUNABLE_KEYS)} -- those are the two settings guide section 6 "
            f"permits to be tuned per arm. Everything else must stay shared in base.yaml."
        )
    return {k: float(v) for k, v in tuned.items()}


def _apply_overrides(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Apply $OBJ1_OVERRIDES (dotted paths), restricted to OVERRIDE_ALLOWED_PREFIXES."""
    raw = os.environ.get("OBJ1_OVERRIDES", "").strip()
    if not raw:
        return cfg, {}
    try:
        over = json.loads(raw)
    except json.JSONDecodeError as e:
        raise FairnessViolation(f"OBJ1_OVERRIDES is not valid JSON: {e}") from e
    if not isinstance(over, dict):
        raise FairnessViolation("OBJ1_OVERRIDES must be a JSON object of dotted paths")

    cfg = copy.deepcopy(cfg)
    for path, value in over.items():
        if not any(path == p or path.startswith(p) for p in OVERRIDE_ALLOWED_PREFIXES):
            raise FairnessViolation(
                f"OBJ1_OVERRIDES may not set '{path}'. Allowed prefixes: "
                f"{list(OVERRIDE_ALLOWED_PREFIXES)}. Anything outside them would let a "
                f"sweep quietly change the shared experimental setup."
            )
        parts = path.split(".")
        node = cfg
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = value
    return cfg, over


def load_config(arm: str, scenario: str, use_tuned: bool = True) -> Dict[str, Any]:
    """Merge base + arm + scenario (+ tuned), refusing any arm-level override of a shared key."""
    base = _read_yaml(CONFIGS / "base.yaml")
    arm_cfg = _read_yaml(CONFIGS / f"arm_{arm.lower()}.yaml")
    scen_cfg = _read_yaml(CONFIGS / f"scenario_{scenario.lower()}.yaml")

    # --- fairness enforcement -------------------------------------------------
    illegal = set(arm_cfg) - ARM_ALLOWED_TOP_LEVEL
    if illegal:
        raise FairnessViolation(
            f"arm_{arm.lower()}.yaml sets shared key(s) {sorted(illegal)}. "
            f"An arm may only set {sorted(ARM_ALLOWED_TOP_LEVEL)}; everything else must "
            f"come from base.yaml so that the only difference between arms is the "
            f"knowledge component (guide section 5)."
        )
    _check_tuned_block(arm_cfg.get("tuned"), f"arm_{arm.lower()}.yaml")

    cfg = _deep_merge(base, arm_cfg)
    cfg = _deep_merge(cfg, scen_cfg)
    cfg.setdefault("arm", arm.upper())
    cfg.pop("tuned", None)

    # --- tuned optimiser settings, from the tuning stage ----------------------
    tuned_path = TUNED_DIR / f"{arm.upper()}_{scenario.lower()}.yaml"
    tuned: Dict[str, Any] = {}
    source = "base defaults (arm not yet tuned)"
    tuned_knowledge: Dict[str, Any] = {}
    if use_tuned and tuned_path.exists():
        doc = _read_yaml(tuned_path)
        tuned = _check_tuned_block(doc.get("tuned"), str(tuned_path.name))
        for k, v in tuned.items():
            cfg["agent"][k] = v
        # The grid may also have searched the arm's own knowledge hyperparameter
        # (A2's lambda, A3's bc_epochs). That is a legitimate per-arm difference --
        # `knowledge` is precisely the block section 5 allows to differ -- but tuning
        # must not be able to INTRODUCE a mechanism, so only keys the arm already
        # declares are accepted.
        tuned_knowledge = doc.get("knowledge") or {}
        if tuned_knowledge:
            if not isinstance(tuned_knowledge, dict):
                raise FairnessViolation(f"{tuned_path.name}: `knowledge:` must be a mapping")
            declared = set(cfg.get("knowledge") or {})
            unknown = set(tuned_knowledge) - declared
            if unknown:
                raise FairnessViolation(
                    f"{tuned_path.name}: `knowledge:` introduces {sorted(unknown)}, which "
                    f"arm_{arm.lower()}.yaml does not declare. Tuning may only change the "
                    f"value of a knowledge hyperparameter, never add a new one."
                )
            cfg["knowledge"] = _deep_merge(cfg["knowledge"], tuned_knowledge)
        source = str(tuned_path.relative_to(ROOT)).replace("\\", "/")
    cfg["tuning_applied"] = {
        "source": source,
        "values": tuned,
        "knowledge_values": tuned_knowledge,
        "selected_on_seed_set": "tuning" if (tuned or tuned_knowledge) else None,
    }

    cfg, overrides = _apply_overrides(cfg)
    if overrides:
        cfg["tuning_applied"]["runtime_overrides"] = overrides
    return cfg


# ---------------------------------------------------------------- fingerprinting

def _strip_unshared(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Everything that must be identical across arms on one scenario.

    Excluded: the arm label, its knowledge block, the tuning provenance, and the two
    keys section 6 permits to be tuned per arm. Everything else -- environment, episode
    limit, budget, evaluation protocol, seed sets, network shape, every other PPO
    hyperparameter -- is in, so a hash mismatch means a real fairness break.
    """
    shared = {k: v for k, v in cfg.items()
              if k not in ("arm", "knowledge", "tuned", "tuning_applied")}
    if "agent" in shared:
        shared["agent"] = {k: v for k, v in shared["agent"].items()
                           if k not in TUNABLE_KEYS}
    return shared


def shared_fingerprint(cfg: Dict[str, Any]) -> str:
    """Hash of every setting that must be identical across arms.

    Two runs of different arms on the same scenario must produce the same fingerprint.
    analysis/aggregate.py checks this and refuses to compare runs whose shared settings
    diverged, which catches a fairness break after the fact as well as before.
    """
    blob = json.dumps(_strip_unshared(cfg), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _flatten(d: Any, prefix: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        out[prefix] = d
    return out


def divergence_report(cfg_a: Dict[str, Any], cfg_b: Dict[str, Any]) -> List[str]:
    """Every setting that differs between two configs, ignoring arm/knowledge/provenance.

    This is the honest version of the fingerprint check once per-arm tuning is allowed:
    it should return exactly the tuned keys, and a reviewer can read the list instead of
    trusting a hash.
    """
    fa, fb = _flatten(_strip_unshared(cfg_a)), _flatten(_strip_unshared(cfg_b))
    diffs = [k for k in sorted(set(fa) | set(fb)) if fa.get(k, "<missing>") != fb.get(k, "<missing>")]
    return diffs


def tuned_values(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {k: cfg["agent"][k] for k in sorted(TUNABLE_KEYS)}


# ---------------------------------------------------------------- provenance

def _git_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True,
            timeout=15,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _git_dirty() -> bool:
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(ROOT), capture_output=True,
            text=True, timeout=15,
        )
        return bool(out.stdout.strip())
    except Exception:
        return False


def library_versions() -> Dict[str, str]:
    """Pinned versions recorded in every run, so a result can be traced to its stack."""
    vers = {"python": sys.version.split()[0], "platform": platform.platform()}
    for mod in ("torch", "numpy", "scipy", "pandas", "nasim", "gymnasium", "yaml"):
        try:
            m = __import__(mod)
            vers[mod] = str(getattr(m, "__version__", "unknown"))
        except Exception:
            vers[mod] = "missing"
    return vers


def run_metadata(cfg: Dict[str, Any], seed: int, seed_set: str) -> Dict[str, Any]:
    return {
        "arm": cfg["arm"],
        "scenario": cfg["scenario"]["name"],
        "seed": seed,
        "seed_set": seed_set,
        "shared_fingerprint": shared_fingerprint(cfg),
        "tuned": tuned_values(cfg),
        "tuning_applied": cfg.get("tuning_applied", {}),
        "git_commit": _git_commit(),
        "git_dirty": _git_dirty(),
        "libraries": library_versions(),
        "config": cfg,
    }
