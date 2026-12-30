"""Edge layer: compute and memory accounting for subtasks on a small GPU (EdgeVLA x TaskFlux).

TaskFlux decides *what* to do when a feature changes: which built steps stay, which come off, what is
built next, and whether the change may merge. This module decides *how much it costs to do it on a
4 GB GPU* and spends compute where it matters:

* ``LatencyModel`` turns the EdgeVLA measurements (seconds per action chunk against the number of
  denoising steps, measured on an RTX 3050 4 GB laptop) into a per-operation time.
* ``ComputePolicy`` chooses the denoising steps for each operation. The risk-aware policy uses what the
  process already knows about a step (cannot be undone, damages the part, sits under a cover) to give
  full compute to the operations where a slip is expensive and cheap compute to the rest.
* ``VramBudget`` checks that the base policy and its adapters are resident together, and says whether
  an adapter for a new skill can be trained on this GPU or has to be trained elsewhere.

What is measured and what is assumed. The latency table and the memory figures come from EdgeVLA and
TaskFlux measurements. The *success* of an operation as a function of the number of steps is NOT
measured yet (EdgeVLA's closed-loop success runs are pending); ``SuccessModel`` is an explicit
assumption with parameters that experiments sweep. Results that depend on it are conditional.
"""
from __future__ import annotations

import csv
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .process import Step
from .subtask import Executor, Subtask, SubtaskManager

# EdgeVLA, RTX 3050 Laptop 4 GB, fp16, one 50-action chunk, clock-stable rows (seconds per chunk).
DEFAULT_CHUNK_SECONDS: Dict[int, float] = {10: 1.179, 8: 0.998, 6: 0.814, 4: 0.641, 1: 0.597}
# Peak GPU memory of the policy, EdgeVLA (GB).
DEFAULT_PEAK_GB: Dict[str, float] = {"fp16": 0.954, "fp32": 1.828, "int8": 0.783}
# Fine-tuning SmolVLA (batch 16, fp16 mixed precision) measured on a Colab T4 in TaskFlux (GB).
TRAIN_PEAK_GB = 4.93
REFERENCE_STEPS = 10


class LatencyModel:
    """Seconds per chunk as a straight line in the number of denoising steps (a fit to measured rows)."""

    def __init__(self, table: Optional[Dict[int, float]] = None) -> None:
        pts = sorted((table or DEFAULT_CHUNK_SECONDS).items())
        n = len(pts)
        mx = sum(s for s, _ in pts) / n
        my = sum(t for _, t in pts) / n
        sxx = sum((s - mx) ** 2 for s, _ in pts)
        self.slope = sum((s - mx) * (t - my) for s, t in pts) / sxx if sxx else 0.0
        self.intercept = my - self.slope * mx
        self.points = dict(pts)

    @classmethod
    def from_csv(cls, path: str | Path) -> "LatencyModel":
        """Read EdgeVLA's profile table: fp16 rows of the steps sweep whose GPU clock stayed steady."""
        table: Dict[int, float] = {}
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("status") != "ok" or r.get("factor") != "steps" or r.get("precision") != "fp16":
                    continue
                try:
                    lo, hi = float(r["sm_clock_min_mhz"]), float(r["sm_clock_max_mhz"])
                    if lo < 0.85 * hi:
                        continue
                    table[int(float(r["num_steps"]))] = float(r["p50_ms"]) / 1000.0
                except (KeyError, ValueError):
                    continue
        return cls(table or None)

    def chunk_s(self, steps: int) -> float:
        return max(0.05, self.intercept + self.slope * steps)


@dataclass(frozen=True)
class Knobs:
    steps: int = 10
    precision: str = "fp16"


def risk(step: Step, op: str) -> float:
    """0 to 1: how costly a slip on this operation is, from what the process already records."""
    r = 0.0
    if op == "do":
        if step.irreversible:
            r = 1.0                       # cannot be taken back
        if step.covered_by:
            r = max(r, 0.5)               # will be buried by a cover later; a bad one means taking the cover off
        if step.tool is not None:
            r = max(r, 0.4)               # tool operations are the precise ones
    else:
        r = min(1.0, step.undo_damage * 5.0)
    return r


class ComputePolicy:
    name = "policy"

    def knobs(self, op: str, step: Step) -> Knobs:
        raise NotImplementedError


class MaxCompute(ComputePolicy):
    name = "max"

    def knobs(self, op: str, step: Step) -> Knobs:
        return Knobs(10)


class MinCompute(ComputePolicy):
    name = "min"

    def __init__(self, steps: int = 4) -> None:
        self.steps = steps

    def knobs(self, op: str, step: Step) -> Knobs:
        return Knobs(self.steps)


class RiskAware(ComputePolicy):
    name = "risk_aware"

    def __init__(self, high: int = 10, low: int = 4, threshold: float = 0.4) -> None:
        self.high, self.low, self.threshold = high, low, threshold

    def knobs(self, op: str, step: Step) -> Knobs:
        return Knobs(self.high if risk(step, op) >= self.threshold else self.low)


@dataclass(frozen=True)
class SuccessModel:
    """ASSUMPTION, not a measurement: how an operation's success falls as the denoising steps are cut.

    p = p_ref - d_max * (10 - steps) / 9 * (1 + risk_gain * risk), clamped to [0, 1]. ``d_max`` is the
    loss at one step for a risk-free operation; risky operations lose ``risk_gain`` times more.
    """
    p_ref: float = 0.92
    d_max: float = 0.10
    risk_gain: float = 3.0

    def p_do(self, step: Step, steps: int) -> float:
        cut = (REFERENCE_STEPS - steps) / (REFERENCE_STEPS - 1)
        return min(1.0, max(0.0, self.p_ref - self.d_max * cut * (1.0 + self.risk_gain * risk(step, "do"))))

    def p_undo(self, step: Step, steps: int) -> float:
        cut = (REFERENCE_STEPS - steps) / (REFERENCE_STEPS - 1)
        base = 1.0 - step.undo_damage
        return min(1.0, max(0.0, base - self.d_max * cut * (1.0 + self.risk_gain * risk(step, "undo"))))


def op_seconds(step: Step, op: str, knobs: Knobs, latency: LatencyModel, model_fraction: float) -> float:
    """Time of one attempt. ``model_fraction`` of the step's recorded time is model inference (assumed)."""
    base = step.forward_cost if op == "do" else step.undo_cost
    scale = latency.chunk_s(knobs.steps) / latency.chunk_s(REFERENCE_STEPS)
    return base * ((1.0 - model_fraction) + model_fraction * scale)


@dataclass
class OpRecord:
    op: str
    step: str
    knobs: Knobs
    seconds: float
    attempts: int
    ok: bool


@dataclass
class Ledger:
    records: List[OpRecord] = field(default_factory=list)

    @property
    def seconds(self) -> float:
        return sum(r.seconds for r in self.records)


def plan_seconds(sub: Subtask, manager: SubtaskManager, policy: ComputePolicy, latency: LatencyModel,
                 model_fraction: float = 0.5) -> float:
    """Expected time of a subtask's plan under a compute policy, with no retries."""
    old, new = manager.main.process, sub.process
    total = 0.0
    for op, s in sub.ops:
        st = old.steps[s] if op == "undo" else new.steps[s]       # type: ignore[union-attr]
        total += op_seconds(st, op, policy.knobs(op, st), latency, model_fraction)
    return total


def simulated_executor(rng: random.Random, manager: SubtaskManager, policy: ComputePolicy, latency: LatencyModel,
                       success: SuccessModel, model_fraction: float = 0.5, max_retries: int = 2
                       ) -> Tuple[Executor, Ledger]:
    """An executor that charges edge time per operation and fails with the assumed success model."""
    ledger = Ledger()

    def run(op: str, step_id: str, sub: Subtask) -> bool:
        old, new = manager.main.process, sub.process
        st = old.steps[step_id] if op == "undo" else new.steps[step_id]     # type: ignore[union-attr]
        k = policy.knobs(op, st)
        p = success.p_undo(st, k.steps) if op == "undo" else success.p_do(st, k.steps)
        t = op_seconds(st, op, k, latency, model_fraction)
        attempts, ok, spent = 0, False, 0.0
        while attempts <= max_retries and not ok:
            attempts += 1
            spent += t
            ok = rng.random() < p
            if op == "undo" and not ok:
                break                                                       # a failed undo damages the part
        ledger.records.append(OpRecord(op, step_id, k, spent, attempts, ok))
        return ok

    return run, ledger


@dataclass(frozen=True)
class VramBudget:
    """What a small GPU can hold. ``reserve_gb`` is left for the display and the driver (assumption)."""
    total_gb: float = 4.0
    reserve_gb: float = 0.5
    adapter_gb: float = 0.1          # one LoRA adapter resident (assumption; adapters are small)
    headroom_gb: float = 0.3         # activations and the key-value cache while running (assumption)

    @property
    def usable_gb(self) -> float:
        return self.total_gb - self.reserve_gb

    def resident_gb(self, precision: str = "fp16", adapters: int = 0) -> float:
        return DEFAULT_PEAK_GB[precision] + adapters * self.adapter_gb + self.headroom_gb

    def fits(self, precision: str = "fp16", adapters: int = 0) -> bool:
        return self.resident_gb(precision, adapters) <= self.usable_gb

    def max_adapters(self, precision: str = "fp16") -> int:
        n = 0
        while self.fits(precision, n + 1):
            n += 1
            if n > 1000:
                break
        return n

    def can_train_locally(self) -> bool:
        return TRAIN_PEAK_GB <= self.usable_gb


def adapter_action(new_skills: Sequence[str], budget: VramBudget) -> Dict[str, object]:
    """What to do about steps the base policy has no skill for."""
    if not new_skills:
        return {"action": "none", "reason": "every step is a skill the base policy already has"}
    if budget.can_train_locally():
        return {"action": "train_local", "skills": list(new_skills),
                "reason": f"training needs about {TRAIN_PEAK_GB} GB and {budget.usable_gb:.1f} GB is usable"}
    return {"action": "offload_train", "skills": list(new_skills),
            "reason": (f"training needs about {TRAIN_PEAK_GB} GB but only {budget.usable_gb:.1f} GB is usable here; "
                       "train the adapter on a cloud GPU, bring it back, and let the retention gate decide the merge")}


def edge_report(manager: SubtaskManager, sub: Subtask, policy: ComputePolicy, latency: LatencyModel,
                budget: VramBudget, known_skills: Optional[set] = None, model_fraction: float = 0.5,
                precision: str = "fp16") -> Dict[str, object]:
    """Everything the edge layer says about a proposed subtask."""
    known = set(manager.main.process.steps) if known_skills is None else set(known_skills)
    new_skills = sorted({s for _, s in sub.ops if s not in known})
    return {
        "subtask": sub.change.name,
        "status": sub.status.value,
        "policy": policy.name,
        "est_seconds": plan_seconds(sub, manager, policy, latency, model_fraction) if sub.process else None,
        "vram_resident_gb": round(budget.resident_gb(precision), 3),
        "vram_fits": budget.fits(precision),
        "adapter": adapter_action(new_skills, budget),
    }
