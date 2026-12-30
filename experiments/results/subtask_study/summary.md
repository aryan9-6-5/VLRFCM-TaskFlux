# Union study: dynamic feature changes under an edge budget (simulated)

trials per kind: 400; kinds: add_leaf, add_under_cover, modify_unshared, modify_shared, modify_shared_ok, id_collision, missing_tool; total trials: 2800; latency model: slope 0.067 s per step, intercept 0.455 s (points {1: 0.597, 4: 0.641, 6: 0.814, 8: 0.998, 10: 1.179}); model fraction 0.5 (assumed).

Labels are fixed by how each change was constructed. Success of an operation versus denoising steps is an ASSUMPTION (base: p_ref 0.92, d_max 0.10, risk_gain 3); see the sensitivity table.


### Trials labelled `ok`

| system | n | asked | blocked | collision | done | done_silent_break | exec_failure | failed | false_merge | invalid | merged | rejected | stale_part | unsafe rate (95% CI) | mean time s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| subtask+max | 1097 | 2 | 0 | 0 | 0 | 0 | 0 | 31 | 0 | 0 | 1064 | 0 | 0 | 0.000 (0.000-0.003) | 154.6 |
| subtask+min | 1097 | 2 | 0 | 0 | 0 | 0 | 0 | 161 | 0 | 0 | 934 | 0 | 0 | 0.000 (0.000-0.003) | 139.8 |
| subtask+risk_aware | 1097 | 2 | 0 | 0 | 0 | 0 | 0 | 89 | 0 | 0 | 1006 | 0 | 0 | 0.000 (0.000-0.003) | 138.9 |
| inplace | 1097 | 0 | 0 | 308 | 434 | 153 | 4 | 0 | 0 | 0 | 0 | 0 | 198 | 0.601 (0.571-0.629) | 117.0 |
| restart | 1097 | 0 | 0 | 0 | 738 | 349 | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0.318 (0.291-0.346) | 375.8 |

### Trials labelled `blocked`

| system | n | asked | blocked | collision | done | done_silent_break | exec_failure | failed | false_merge | invalid | merged | rejected | stale_part | unsafe rate (95% CI) | mean time s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| subtask+max | 1703 | 0 | 1703 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.000 (0.000-0.002) | 0.0 |
| subtask+min | 1703 | 0 | 1703 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.000 (0.000-0.002) | 0.0 |
| subtask+risk_aware | 1703 | 0 | 1703 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.000 (0.000-0.002) | 0.0 |
| inplace | 1703 | 0 | 0 | 54 | 0 | 354 | 401 | 0 | 0 | 400 | 0 | 0 | 494 | 0.530 (0.506-0.553) | 75.3 |
| restart | 1703 | 0 | 0 | 0 | 54 | 848 | 401 | 0 | 0 | 400 | 0 | 0 | 0 | 0.498 (0.474-0.522) | 283.5 |

### Subtask layer: outcome by kind of change (risk-aware compute)

| kind | label | n | merged | blocked | asked | failed | rejected | false_merge |
|---|---|---|---|---|---|---|---|---|
| add_leaf | ok | 436 | 426 | 0 | 0 | 10 | 0 | 0 |
| add_under_cover | mixed | 364 | 269 | 54 | 2 | 39 | 0 | 0 |
| modify_unshared | blocked | 400 | 0 | 400 | 0 | 0 | 0 | 0 |
| modify_shared | blocked | 400 | 0 | 400 | 0 | 0 | 0 | 0 |
| modify_shared_ok | mixed | 400 | 311 | 49 | 0 | 40 | 0 | 0 |
| id_collision | blocked | 400 | 0 | 400 | 0 | 0 | 0 | 0 |
| missing_tool | blocked | 400 | 0 | 400 | 0 | 0 | 0 | 0 |

Conflict recall (blocked-by-construction changes that were stopped): 1703/1703 = 1.000 (95% CI 0.998-1.000).
Benign changes merged: 1006/1097 = 0.917 (95% CI 0.899-0.932); the rest are operations that failed under the assumed success model, or were stopped to ask the operator.

### Compute policy on benign changes, by assumed success model

| d_max | risk_gain | policy | n | merged rate | mean time s |
|---|---|---|---|---|---|
| 0.05 | 1.0 | max | 1097 | 0.970 | 155.0 |
| 0.05 | 1.0 | min | 1097 | 0.934 | 130.8 |
| 0.05 | 1.0 | risk_aware | 1097 | 0.944 | 137.7 |
| 0.05 | 3.0 | max | 1097 | 0.970 | 155.0 |
| 0.05 | 3.0 | min | 1097 | 0.919 | 132.9 |
| 0.05 | 3.0 | risk_aware | 1097 | 0.943 | 137.7 |
| 0.1 | 1.0 | max | 1097 | 0.970 | 155.0 |
| 0.1 | 1.0 | min | 1097 | 0.884 | 134.9 |
| 0.1 | 1.0 | risk_aware | 1097 | 0.912 | 139.2 |
| 0.1 | 3.0 | max | 1097 | 0.970 | 155.0 |
| 0.1 | 3.0 | min | 1097 | 0.847 | 139.7 |
| 0.1 | 3.0 | risk_aware | 1097 | 0.911 | 139.2 |
| 0.2 | 1.0 | max | 1097 | 0.970 | 155.0 |
| 0.2 | 1.0 | min | 1097 | 0.778 | 143.7 |
| 0.2 | 1.0 | risk_aware | 1097 | 0.844 | 142.7 |
| 0.2 | 3.0 | max | 1097 | 0.970 | 155.0 |
| 0.2 | 3.0 | min | 1097 | 0.603 | 152.9 |
| 0.2 | 3.0 | risk_aware | 1097 | 0.840 | 142.3 |

### What fits in GPU memory (figures: EdgeVLA peak memory, TaskFlux training peak 4.93 GB; reserve/headroom assumed)

| GPU memory (GB) | policy + 1 adapter fits (fp16) | max resident adapters | can train an adapter here |
|---|---|---|---|
| 3 | True | 12 | False |
| 4 | True | 22 | False |
| 6 | True | 42 | True |
| 8 | True | 62 | True |
| 12 | True | 102 | True |
| 16 | True | 142 | True |

With a 4 GB GPU: {"action": "offload_train", "skills": ["new_skill"], "reason": "training needs about 4.93 GB but only 3.5 GB is usable here; train the adapter on a cloud GPU, bring it back, and let the retention gate decide the merge"}

Runtime 5.2 s.