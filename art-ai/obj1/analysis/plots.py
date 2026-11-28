"""Objective 1 figures.

    python -m analysis.plots --scenario small

Reads  results/<scenario>/curves.csv and runs.csv
Writes results/<scenario>/figures/*.png and *.pdf (300 dpi, vector PDF for the thesis)

Three figures, one per question the guide's section 8 asks:

  fig1_learning_curves  -- does the arm learn faster? IQM across seeds with a 95%
                           bootstrap band, success rate and unshaped return.
  fig2_performance_prof -- what fraction of seeds have reached the success threshold by
                           a given number of steps? This is the honest way to show
                           steps-to-threshold with censored runs: a curve that ends
                           below 1.0 is showing you the censoring directly, rather than
                           hiding it inside a mean.
  fig3_final_iqm        -- end-of-training IQM with a 95% bootstrap CI per arm.

Design notes, so the figures are legible where they will actually be read:
  * The four-hue categorical palette is validated colourblind-safe for all pairs on a
    white surface (OKLab CVD Delta E >= 10.2, normal-vision >= 21.8).
  * Colour is never the only channel: each arm also has its own line style and marker,
    so the figures survive greyscale printing, and every line carries a direct label at
    its right-hand end in addition to the legend.
  * One y-axis per panel. Success rate and return are different scales, so they get
    separate panels rather than a twin axis.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Sequence

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .stats import ALPHA, BOOT_SEED, N_BOOT, iqm

ROOT = Path(__file__).resolve().parent.parent

# Validated all-pairs colourblind-safe on #ffffff (scripts/validate_palette.js).
STYLE: Dict[str, Dict[str, object]] = {
    "A0": {"c": "#257de0", "ls": "-",  "m": "o", "label": "A0  baseline"},
    "A1": {"c": "#ec4647", "ls": "--", "m": "s", "label": "A1  action masking"},
    "A2": {"c": "#00b894", "ls": "-.", "m": "^", "label": "A2  reward shaping"},
    "A3": {"c": "#f2a600", "ls": ":",  "m": "D", "label": "A3  demonstrations"},
    "A4": {"c": "#6a4ce2", "ls": (0, (3, 1, 1, 1)), "m": "v", "label": "A4  mask + demos"},
}
TEXT, MUTED, GRID = "#191919", "#666666", "#d9d9d9"


def _rc() -> None:
    plt.rcParams.update({
        "figure.dpi": 120, "savefig.dpi": 300, "savefig.bbox": "tight",
        "font.size": 9, "axes.titlesize": 10, "axes.labelsize": 9,
        "legend.fontsize": 8, "xtick.labelsize": 8, "ytick.labelsize": 8,
        "axes.edgecolor": MUTED, "axes.labelcolor": TEXT, "text.color": TEXT,
        "xtick.color": MUTED, "ytick.color": MUTED,
        "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
        "grid.alpha": 0.9, "axes.axisbelow": True,
        "axes.spines.top": False, "axes.spines.right": False,
        "figure.facecolor": "white", "axes.facecolor": "white",
        "pdf.fonttype": 42, "ps.fonttype": 42,
    })


def _band(mat: np.ndarray, n_boot: int = N_BOOT, seed: int = BOOT_SEED):
    """IQM and a percentile bootstrap band over SEEDS, at each evaluation point.

    mat is (n_seeds, n_points). Seeds are resampled as whole curves, not per point, so
    the band reflects between-seed variability rather than smoothing it away.
    """
    n = mat.shape[0]
    centre = np.array([iqm(mat[:, j]) for j in range(mat.shape[1])])
    if n < 2:
        return centre, centre, centre
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(n_boot, n))
    draws = np.empty((n_boot, mat.shape[1]))
    for b in range(n_boot):
        sub = mat[idx[b]]
        draws[b] = [iqm(sub[:, j]) for j in range(mat.shape[1])]
    return (centre,
            np.percentile(draws, 100 * ALPHA / 2, axis=0),
            np.percentile(draws, 100 * (1 - ALPHA / 2), axis=0))


def _pivot(curves: pd.DataFrame, arm: str, col: str):
    sub = curves[curves["arm"] == arm]
    if sub.empty:
        return None, None
    wide = sub.pivot_table(index="seed", columns="env_steps", values=col, aggfunc="mean")
    wide = wide.dropna(axis=1, how="any")
    if wide.empty:
        return None, None
    return wide.columns.to_numpy(dtype=float), wide.to_numpy(dtype=float)


def _kfmt(x, _pos=None) -> str:
    """Axis labels as 50k / 1.2M. Raw step counts collide at this figure width."""
    x = float(x)
    if abs(x) >= 1e6:
        return f"{x/1e6:g}M"
    if abs(x) >= 1e3:
        return f"{x/1e3:g}k"
    return f"{x:g}"


def _steps_axis(ax) -> None:
    ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(nbins=5, integer=True))
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_kfmt))


def _direct_label(ax, x: float, y: float, text: str, colour: str) -> None:
    ax.annotate(text, xy=(x, y), xytext=(4, 0), textcoords="offset points",
                va="center", ha="left", fontsize=7.5, color=TEXT, clip_on=False)


def fig_learning_curves(curves: pd.DataFrame, scenario: str, thr: float, out: Path) -> None:
    arms = [a for a in STYLE if a in set(curves["arm"])]
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.5))
    panels = [("eval_success_rate", "Goal-reach rate (50 eval episodes)", axes[0]),
              ("eval_return", "Mean episode return (unshaped)", axes[1])]

    # A fast bootstrap for the band: fewer resamples than the statistics, because a
    # figure band does not need 10,000 and the curve is drawn at every eval point.
    for col, ylab, ax in panels:
        for arm in arms:
            st = STYLE[arm]
            xs, mat = _pivot(curves, arm, col)
            if xs is None:
                continue
            c, lo, hi = _band(mat, n_boot=2000)
            ax.fill_between(xs, lo, hi, color=st["c"], alpha=0.16, linewidth=0)
            ax.plot(xs, c, color=st["c"], linestyle=st["ls"], linewidth=2.0,
                    marker=st["m"], markersize=4, markevery=max(1, len(xs) // 6),
                    label=st["label"], solid_capstyle="round")
            _direct_label(ax, xs[-1], c[-1], arm, st["c"])
        ax.set_xlabel("environment steps")
        ax.set_ylabel(ylab)
        ax.margins(x=0.12)
        _steps_axis(ax)
        if col == "eval_success_rate":
            ax.axhline(thr, color=MUTED, linewidth=1.0, linestyle=(0, (2, 2)))
            ax.annotate(f"success threshold {thr:.0%}", xy=(0.02, thr), xycoords=("axes fraction", "data"),
                        xytext=(0, 4), textcoords="offset points", fontsize=7, color=MUTED)
            ax.set_ylim(-0.04, 1.08)

    # The legend goes BELOW the panels: inside the axes it sits on top of the data,
    # and every line is directly labelled at its right-hand end anyway.
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 0.02),
               ncol=min(4, len(labels)), frameon=False, handlelength=2.8,
               columnspacing=2.2)
    fig.suptitle(f"Learning curves, scenario '{scenario}' "
                 f"(IQM over seeds, shaded 95% bootstrap CI)", y=1.03, fontsize=10.5)
    fig.tight_layout()
    for ext in ("png", "pdf"):
        fig.savefig(out / f"fig1_learning_curves_{scenario}.{ext}")
    plt.close(fig)


def fig_performance_profile(runs: pd.DataFrame, scenario: str, out: Path) -> None:
    """Fraction of seeds that have reached the success threshold by step x.

    A censored run (never reached the threshold) simply never steps up, so an arm whose
    curve plateaus below 1.0 is telling you what fraction of its seeds failed -- the
    information a mean steps-to-threshold would destroy.
    """
    arms = [a for a in STYLE if a in set(runs["arm"])]
    fig, ax = plt.subplots(figsize=(5.4, 3.6))
    budget = float(runs["steps_to_threshold"].max())
    grid = np.linspace(0, budget, 400)

    for arm in arms:
        st = STYLE[arm]
        sub = runs[runs["arm"] == arm]
        reached = sub.loc[~sub["threshold_censored"], "steps_to_threshold"].to_numpy(float)
        n = len(sub)
        frac = np.array([(reached <= g).sum() / n for g in grid])
        ax.step(grid, frac, where="post", color=st["c"], linestyle=st["ls"],
                linewidth=2.0, label=st["label"])
        _direct_label(ax, grid[-1], frac[-1], f"{arm}  {frac[-1]:.0%}", st["c"])

    ax.set_xlabel("environment steps")
    ax.set_ylabel("fraction of seeds reaching threshold")
    ax.set_ylim(-0.04, 1.08)
    ax.margins(x=0.16)
    _steps_axis(ax)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.22), ncol=2,
              frameon=False, handlelength=2.8)
    ax.set_title(f"Steps-to-threshold profile, '{scenario}'\n"
                 f"(a curve below 1.0 at the right edge is censoring, not missing data)",
                 fontsize=9.5)
    for ext in ("png", "pdf"):
        fig.savefig(out / f"fig2_performance_profile_{scenario}.{ext}")
    plt.close(fig)


def fig_final_iqm(runs: pd.DataFrame, scenario: str, out: Path) -> None:
    from .stats import bootstrap_ci
    metrics = [("final_solve_rate", "Final goal-reach rate", False),
               ("steps_to_threshold", "Steps to 80% threshold\n(censored runs at budget)", True),
               ("final_mean_return", "Final return (unshaped)", False)]
    arms = [a for a in STYLE if a in set(runs["arm"])]
    fig, axes = plt.subplots(1, len(metrics), figsize=(10.2, 2.9))

    for ax, (col, title, _lower) in zip(axes, metrics):
        ys = np.arange(len(arms))[::-1]
        for y, arm in zip(ys, arms):
            st = STYLE[arm]
            v = runs.loc[runs["arm"] == arm, col].to_numpy(float)
            v = v[np.isfinite(v)]
            if v.size == 0:
                continue
            c = iqm(v)
            lo, hi = bootstrap_ci(v, iqm, n_boot=4000)
            if np.isfinite(lo):
                ax.plot([lo, hi], [y, y], color=st["c"], linewidth=2.0,
                        solid_capstyle="round")
            ax.plot([c], [y], marker=st["m"], markersize=7, color=st["c"],
                    markeredgecolor="white", markeredgewidth=1.2, zorder=3)
            txt = _kfmt(c) if col == "steps_to_threshold" else f"{c:,.3g}"
            ax.annotate(txt, xy=(c, y), xytext=(0, 8), textcoords="offset points",
                        ha="center", fontsize=7.5, color=TEXT)
        if col == "steps_to_threshold":
            ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_kfmt))
        ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(nbins=4))
        ax.set_yticks(ys)
        ax.set_yticklabels(arms)
        ax.set_title(title, fontsize=9)
        ax.grid(axis="y", visible=False)
        ax.margins(x=0.18, y=0.28)

    fig.suptitle(f"End-of-training performance, '{scenario}' (IQM, 95% bootstrap CI)",
                 y=1.06, fontsize=10.5)
    fig.tight_layout()
    for ext in ("png", "pdf"):
        fig.savefig(out / f"fig3_final_iqm_{scenario}.{ext}")
    plt.close(fig)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--results", default=str(ROOT / "results"))
    p.add_argument("--threshold", type=float, default=0.8)
    a = p.parse_args()

    base = Path(a.results) / a.scenario
    out = base / "figures"
    out.mkdir(parents=True, exist_ok=True)
    _rc()

    runs = pd.read_csv(base / "runs.csv")
    cpath = base / "curves.csv"
    if cpath.exists():
        fig_learning_curves(pd.read_csv(cpath), a.scenario, a.threshold, out)
    fig_performance_profile(runs, a.scenario, out)
    fig_final_iqm(runs, a.scenario, out)
    for f in sorted(out.glob(f"*_{a.scenario}.*")):
        try:
            print(f"  -> {f.relative_to(ROOT)}")
        except ValueError:          # --results pointed outside the project tree
            print(f"  -> {f}")


if __name__ == "__main__":
    main()
