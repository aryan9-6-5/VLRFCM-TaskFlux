"""Subtasks for dynamic feature changes: fork, isolate, complete, merge back through a gate.

A *feature change* arrives while a product is part built: a new step is added, an existing step is
modified, or a new variant is defined. Editing the live process in place is the manual route, and it
goes wrong in four ways: the new step may be blocked by something already built, a modified step may
already be built to the old definition, a step shared with other variants may be changed under them,
and two changes may touch the same step.

This module handles a change the way version control handles a branch:

1. ``propose`` forks the process specification and the workpiece state into a ``Subtask``. The main
   task is not touched. The fork is checked for conflicts and planned with the existing reconciler.
2. ``run`` carries out the subtask's own plan (take off what has to come off, build what is new),
   one operation at a time, on the fork's copy of the state.
3. ``merge`` folds the fork into the main task only if a gate passes: the plan ran to completion,
   the workpiece matches the new variant, the state is valid, the main task has not moved on since
   the fork, there is no blocking conflict, and every other variant is exactly as it was
   (retention). A failed gate never discards the subtask; the main task stays as it was.

What this does not do. The forked state is a logical copy. The physical workpiece is the same object,
so while a subtask runs the main task must be paused (one cell, one workpiece). Isolation therefore
protects the specification and the plan, not the metal. If a subtask fails half way, the workpiece is
in the fork's partial state and ``rollback_plan`` says how to get back to the main target from there.
Rolling back assumes steps that were rebuilt to a modified definition may stay as they are.
"""
from __future__ import annotations

import dataclasses
import itertools
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from .process import Process, ProcessError, Step, Variant
from .reconcile import Cell, Plan, Status, reconcile

fs = frozenset


class Kind(str, Enum):
    ID_COLLISION = "id_collision"                  # adds a step id that already exists
    UNKNOWN_STEP = "unknown_step"                  # modifies a step that does not exist
    INVALID_SPEC = "invalid_spec"                  # the changed specification is not a valid process
    SHARED_STEP_MODIFIED = "shared_step_modified"  # changes a step that other variants use
    OVERLAP = "overlap"                            # another open subtask touches the same step
    IRREVERSIBLE = "irreversible"                  # something that cannot come off is in the way
    TOOL = "tool"                                  # the cell lacks a tool the new work needs
    REACH = "reach"                                # outside the arm's reach
    ZONE = "zone"                                  # inside a human safety zone
    UNKNOWN_VARIANT = "unknown_variant"            # the base variant does not exist
    NEEDS_CONFIRMATION = "needs_confirmation"      # the planner says a restart is cheaper in expectation: ask first
    REWORK = "rework"                              # information: built steps come off and go back on
    DROPS_REQUIREMENT = "drops_requirement"        # information: the new variant no longer needs some steps


@dataclass(frozen=True)
class Conflict:
    kind: Kind
    steps: Tuple[str, ...]
    detail: str
    blocking: bool = True


@dataclass(frozen=True)
class FeatureChange:
    """A dynamic change: new steps, modified steps, and the variant that results.

    The new variant is defined *relative to a base variant* (default: whatever the main task is building
    when the change is proposed): ``required = base.required + include + added steps - exclude``. Defining
    it relative to a base is what lets two independent features compose, and lets a stale feature be
    rebased onto a main task that has moved on.
    """
    name: str
    new_variant: str
    include: FrozenSet[str] = fs()          # existing steps to add to the base variant
    exclude: FrozenSet[str] = fs()          # steps to drop from the base variant
    tolerated: FrozenSet[str] = fs()
    base_variant: Optional[str] = None
    add_steps: Tuple[Step, ...] = ()        # new steps; they are included in the new variant automatically
    modify_steps: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # step id -> field overrides
    shared_ok: bool = False       # the change declares that modifying steps used by other variants is intended

    @property
    def touched(self) -> FrozenSet[str]:
        return fs(s.id for s in self.add_steps) | fs(self.modify_steps)

    def resolve_required(self, process: Process, main_target: str) -> Optional[FrozenSet[str]]:
        base = self.base_variant or main_target
        if base not in process.variants:
            return None
        return (process.variants[base].required | self.include | fs(s.id for s in self.add_steps)) - self.exclude


def apply_change(process: Process, change: FeatureChange, required: FrozenSet[str]) -> Process:
    """The specification with the change applied. Raises ProcessError if the result is not a valid process."""
    steps: List[Step] = []
    for sid in process.order:
        st = process.steps[sid]
        if sid in change.modify_steps:
            kw = dict(change.modify_steps[sid])
            for key in ("requires", "covered_by"):
                if key in kw:
                    kw[key] = fs(kw[key])
            st = dataclasses.replace(st, **kw)
        steps.append(st)
    steps.extend(change.add_steps)
    variants = [v for v in process.variants.values() if v.name != change.new_variant]
    variants.append(Variant(change.new_variant, fs(required), fs(change.tolerated)))
    return Process(steps, variants, process.scrap_cost)


def _dependents_closure(process: Process, seeds: Set[str], within: Set[str]) -> Set[str]:
    out = set(seeds) & within
    stack = list(out)
    while stack:
        s = stack.pop()
        for d in process.dependents[s] & within:
            if d not in out:
                out.add(d)
                stack.append(d)
    return out


@dataclass
class MainTask:
    """The task that is being built right now."""
    process: Process
    target: str
    done: Set[str]
    cell: Cell = field(default_factory=Cell)
    version: int = 0
    history: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.done = set(self.done)
        if not self.process.is_valid_state(self.done):
            raise ValueError("the completed set is not a valid workpiece state")


class SubStatus(str, Enum):
    BLOCKED = "blocked"        # a blocking conflict: nothing was run, nothing can be merged
    READY = "ready"
    RUNNING = "running"
    COMPLETE = "complete"      # the plan ran to the end; awaiting the merge gate
    FAILED = "failed"          # an operation failed part way; see rollback_plan
    MERGED = "merged"
    REJECTED = "rejected"      # complete, but the merge gate refused it
    SUPERSEDED = "superseded"  # replaced by a rebased copy


@dataclass
class Subtask:
    id: int
    change: FeatureChange
    base_version: int
    process: Optional[Process]
    state: Set[str]
    undo: Tuple[str, ...] = ()
    forward: Tuple[str, ...] = ()
    rework: FrozenSet[str] = fs()
    required: FrozenSet[str] = fs()      # the new variant's required steps, resolved at fork time
    est_time: float = 0.0
    conflicts: List[Conflict] = field(default_factory=list)
    status: SubStatus = SubStatus.READY
    cursor: int = 0
    log: List[str] = field(default_factory=list)

    @property
    def ops(self) -> List[Tuple[str, str]]:
        return [("undo", s) for s in self.undo] + [("do", s) for s in self.forward]

    @property
    def blocking(self) -> List[Conflict]:
        return [c for c in self.conflicts if c.blocking]


@dataclass
class MergeReport:
    merged: bool
    gates: Dict[str, bool]
    reasons: List[str]


Executor = Callable[[str, str, Subtask], bool]     # (op, step id, subtask) -> did the operation succeed


def perfect_executor(op: str, step: str, sub: Subtask) -> bool:
    return True


_BLOCKER_KIND = {"irreversible": Kind.IRREVERSIBLE, "tool": Kind.TOOL, "reach": Kind.REACH, "zone": Kind.ZONE}


class SubtaskManager:
    def __init__(self, main: MainTask) -> None:
        self.main = main
        self.subtasks: List[Subtask] = []
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ propose
    def open(self) -> List[Subtask]:
        return [s for s in self.subtasks if s.status in (SubStatus.READY, SubStatus.RUNNING, SubStatus.COMPLETE)]

    def propose(self, change: FeatureChange) -> Subtask:
        main, p = self.main, self.main.process
        sub = Subtask(next(self._ids), change, main.version, None, set(main.done))
        self.subtasks.append(sub)
        cs = sub.conflicts

        required = change.resolve_required(p, main.target)
        if required is None:
            cs.append(Conflict(Kind.UNKNOWN_VARIANT, (), f"base variant '{change.base_variant}' does not exist"))
            return self._blocked(sub)
        sub.required = required
        for s in change.add_steps:
            if s.id in p.steps:
                cs.append(Conflict(Kind.ID_COLLISION, (s.id,), f"step '{s.id}' already exists"))
        for sid in change.modify_steps:
            if sid not in p.steps:
                cs.append(Conflict(Kind.UNKNOWN_STEP, (sid,), f"step '{sid}' does not exist"))
        if not change.shared_ok:
            for sid in change.modify_steps:
                if sid in p.steps:
                    users = sorted(v.name for v in p.variants.values()
                                   if v.name != change.new_variant and sid in v.required | v.tolerated)
                    if users:
                        cs.append(Conflict(Kind.SHARED_STEP_MODIFIED, (sid,),
                                           f"step '{sid}' is also used by variant(s) {', '.join(users)}"))
        for other in self.open():
            if other is sub:
                continue                      # a subtask does not overlap with itself
            both = change.touched & other.change.touched
            if both:
                cs.append(Conflict(Kind.OVERLAP, tuple(sorted(both)),
                                   f"subtask {other.id} ('{other.change.name}') touches the same step(s)"))
        if sub.blocking:
            return self._blocked(sub)

        try:
            fork = apply_change(p, change, required)
        except ProcessError as e:
            cs.append(Conflict(Kind.INVALID_SPEC, (), str(e)))
            return self._blocked(sub)
        sub.process = fork

        # modified steps that are already built have to come off, with everything that depends on them
        modified_done = set(change.modify_steps) & main.done
        rework = _dependents_closure(p, modified_done, set(main.done)) if modified_done else set()
        sub.rework = fs(rework)
        if rework:
            cs.append(Conflict(Kind.REWORK, tuple(sorted(rework)),
                               "built to the old definition: these come off and are rebuilt", blocking=False))
            for s in sorted(rework):
                if p.steps[s].irreversible:
                    cs.append(Conflict(Kind.IRREVERSIBLE, (s,),
                                       f"'{s}' must come off to apply the change but cannot be undone"))
        base_state = set(main.done) - rework
        if not fork.is_valid_state(base_state):
            cs.append(Conflict(Kind.INVALID_SPEC, (), "the workpiece is not a valid state under the changed specification"))
            return self._blocked(sub)

        plan = reconcile(fork, base_state, change.new_variant, main.cell)
        for b in plan.blockers:
            cs.append(Conflict(_BLOCKER_KIND.get(b.kind, Kind.INVALID_SPEC), (b.step,) if not b.chain else b.chain,
                               plan.explanation or b.kind))
        if plan.status == Status.ESCALATE and not plan.blockers:
            cs.append(Conflict(Kind.NEEDS_CONFIRMATION, (), plan.explanation))   # damage risk makes a restart cheaper
        dropped = p.goal(main.target) - required
        if dropped:
            cs.append(Conflict(Kind.DROPS_REQUIREMENT, tuple(sorted(dropped)),
                               f"the new variant no longer needs: {', '.join(sorted(dropped))}", blocking=False))
        if sub.blocking:
            return self._blocked(sub)

        pre = tuple(p.undo_order(rework)) if rework else ()
        sub.undo = pre + tuple(plan.undo)
        sub.forward = tuple(plan.forward)
        sub.est_time = (sum(p.steps[s].undo_cost for s in pre) + plan.undo_time + plan.forward_time)
        sub.log.append(f"forked at version {sub.base_version}: undo {list(sub.undo)}, build {list(sub.forward)}")
        sub.status = SubStatus.READY
        return sub

    def _blocked(self, sub: Subtask) -> Subtask:
        sub.status = SubStatus.BLOCKED
        sub.log.append("blocked: " + "; ".join(f"{c.kind.value} {list(c.steps)}" for c in sub.blocking))
        return sub

    # ---------------------------------------------------------------------- run
    def run(self, sub: Subtask, executor: Executor = perfect_executor) -> Subtask:
        if sub.status not in (SubStatus.READY, SubStatus.RUNNING):
            raise ValueError(f"subtask {sub.id} is {sub.status.value}; it cannot run")
        assert sub.process is not None
        old, new = self.main.process, sub.process
        sub.status = SubStatus.RUNNING
        ops = sub.ops
        while sub.cursor < len(ops):
            op, s = ops[sub.cursor]
            if op == "undo":
                legal = s in sub.state and not (old.dependents[s] & sub.state)
            else:
                legal = new.ready(sub.state, s)
            if not legal:
                sub.status = SubStatus.FAILED
                sub.log.append(f"illegal operation {op} {s}; stopped")
                return sub
            if not executor(op, s, sub):
                sub.status = SubStatus.FAILED
                sub.log.append(f"operation {op} {s} failed; stopped")
                return sub
            if op == "undo":
                sub.state.discard(s)
            else:
                sub.state.add(s)
            sub.cursor += 1
        sub.status = SubStatus.COMPLETE
        sub.log.append("plan complete")
        return sub

    # -------------------------------------------------------------------- merge
    def merge(self, sub: Subtask, extra_gate: Optional[Callable[[Process, Set[str]], bool]] = None) -> MergeReport:
        main = self.main
        nv = sub.change.new_variant
        gates: Dict[str, bool] = {
            "complete": sub.status == SubStatus.COMPLETE,
            "fresh": sub.base_version == main.version,
            "no_blocking_conflict": not sub.blocking,
        }
        if sub.process is not None:
            goal, keep = sub.process.goal(nv), sub.process.keepable(nv)
            gates["target_built"] = goal <= sub.state and sub.state <= keep
            gates["valid_state"] = sub.process.is_valid_state(sub.state)
            gates["retention"] = self._retention_ok(sub)
            if extra_gate is not None:
                gates["extra"] = bool(extra_gate(sub.process, set(sub.state)))
        else:
            gates.update(target_built=False, valid_state=False, retention=False)
        reasons = [name for name, ok in gates.items() if not ok]
        if reasons:
            if sub.status == SubStatus.COMPLETE:
                sub.status = SubStatus.REJECTED
            sub.log.append("merge refused: " + ", ".join(reasons))
            return MergeReport(False, gates, reasons)
        assert sub.process is not None
        main.process = sub.process
        main.target = nv
        main.done = set(sub.state)
        main.version += 1
        main.history.append(f"merged '{sub.change.name}' -> variant {nv} (version {main.version})")
        sub.status = SubStatus.MERGED
        sub.log.append("merged")
        return MergeReport(True, gates, [])

    def _retention_ok(self, sub: Subtask) -> bool:
        old, new = self.main.process, sub.process
        assert new is not None
        for v in old.variants.values():
            if v.name == sub.change.new_variant:
                continue
            if new.variants.get(v.name) != v:
                return False
            if not sub.change.shared_ok:
                for s in v.required | v.tolerated:
                    if old.steps[s] != new.steps[s]:
                        return False
        return True

    # ----------------------------------------------------------- rebase and rollback
    def rebase(self, sub: Subtask) -> Subtask:
        """Re-fork the same change from the main task as it is now; the old subtask is superseded."""
        if sub.status == SubStatus.MERGED:
            raise ValueError("a merged subtask cannot be rebased")
        sub.status = SubStatus.SUPERSEDED
        sub.log.append("superseded by a rebased copy")
        return self.propose(sub.change)

    def rollback_plan(self, sub: Subtask) -> Plan:
        """How to get from the subtask's current (possibly partial) state back to the main target."""
        main = self.main
        p = main.process
        steps = [p.steps[sid] for sid in p.order]
        steps += [s for s in sub.change.add_steps if s.id not in p.steps]
        try:
            process = Process(steps, list(p.variants.values()), p.scrap_cost)
        except ProcessError:
            process = p          # the change itself was invalid, so the subtask never touched the workpiece
        return reconcile(process, sub.state, main.target, main.cell)


@dataclass
class AdaptResult:
    outcome: str                   # merged | blocked | failed | rejected
    subtask: Subtask
    report: Optional[MergeReport] = None
    rollback: Optional[Plan] = None


def adapt(manager: SubtaskManager, change: FeatureChange, executor: Executor = perfect_executor,
          extra_gate: Optional[Callable[[Process, Set[str]], bool]] = None) -> AdaptResult:
    """One call: propose, run, merge; on failure say how to go back."""
    sub = manager.propose(change)
    if sub.status == SubStatus.BLOCKED:
        return AdaptResult("blocked", sub)
    manager.run(sub, executor)
    if sub.status == SubStatus.FAILED:
        return AdaptResult("failed", sub, rollback=manager.rollback_plan(sub))
    report = manager.merge(sub, extra_gate)
    if report.merged:
        return AdaptResult("merged", sub, report)
    return AdaptResult("rejected", sub, report, rollback=manager.rollback_plan(sub))
