# Changing a product mid-build under a small compute budget

Run: `python experiments/subtask_study.py --trials 400` (about 5 seconds, no GPU). Full tables: `experiments/results/subtask_study/summary.md`.

**This is a simulation.** Latency per step comes from laptop measurements in the Edge-VLA project. How often an operation succeeds with fewer denoising steps is an assumption, swept over six settings. Nothing here ran on a robot.

2,800 changes to part-built products, 400 of each of seven kinds. Five systems handle the same change.

| Changes that can go ahead (1,097) | Unsafe outcome | Change completed | Mean time |
|---|---|---|---|
| Subtask layer, full compute | 0% | 97.0% | 155 s |
| Subtask layer, risk-aware compute | 0% | 91.7% | 139 s |
| Subtask layer, minimum compute | 0% | 85.1% | 140 s |
| Edit the plan in place | 60.1% (57.1 to 62.9) | not comparable | 117 s |
| Scrap and restart | 31.8% (29.1 to 34.6) | not comparable | 376 s |

"Unsafe" means a collision, a part built to the old definition, or another product variant silently broken.

## What it shows

- Forking a change and merging it only through a gate avoids the silent failures of editing in place.
- Of 1,703 changes built to contain a conflict, all were stopped. This is a check that the detector works, not evidence about real conflicts: the same definitions of conflict were used to build the trials and to detect them.
- **Risk-aware compute is not a clear win.** It is about 10% faster than full compute and completes fewer changes (91.7% against 97.0%). Its value depends on how much success really drops with fewer steps, and that has not been measured.

## What would settle it

The LIBERO runs in the Edge-VLA repository, which measure success against the number of denoising steps. The assumed success model here should then be replaced by the measured one.
