# Tuned optimiser settings

One file per (arm, scenario), written by `src/tune.py` and **not** hand-edited.

Each file carries at most:

* `tuned:` — only `learning_rate` and `entropy_coef`. `src/config.py` raises
  `FairnessViolation` on any other key, so this block cannot be used to smuggle a
  per-arm change to the environment, the budget or the evaluation protocol.
* `knowledge:` — the arm's own knowledge hyperparameter, if the grid searched one
  (A2's `lambda`, A3's `bc_epochs`). Only keys the arm's `knowledge:` block already
  defines are accepted; tuning cannot introduce a new mechanism.

Every file also records the search log it came from, the seed set used (always
`tuning`, never `final`) and the selection rule, so the choice is reproducible.

If a file is absent the arm runs on `base.yaml` defaults and `config.json` records
`"source": "base defaults (arm not yet tuned)"` — an untuned run is visible in the
output rather than silent.
