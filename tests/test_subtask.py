"""Subtask layer: fork, conflict checks, isolated run, gated merge, rebase, rollback."""
import random

import pytest

from taskflux.process import Process, Step, Variant
from taskflux.reconcile import Cell, Status
from taskflux.subtask import (FeatureChange, Kind, MainTask, SubStatus, SubtaskManager, adapt, perfect_executor)
from taskflux.synth import SynthConfig, random_process

fs = frozenset


def toy() -> Process:
    steps = [
        Step("base", "base plate", 5, 4),
        Step("frame", "frame", 6, 5, requires=fs({"base"})),
        Step("motor", "motor", 10, 9, requires=fs({"frame"}), covered_by=fs({"cover"}), tool="driver"),
        Step("cover", "cover", 4, 3, requires=fs({"frame"})),
        Step("label", "label", 2, 2, requires=fs({"base"})),
        Step("paint", "paint", 8, 0, requires=fs({"frame"}), irreversible=True, irreversible_reason="the paint has cured"),
    ]
    variants = [Variant("X", fs({"base", "frame", "motor", "cover"})),
                Variant("Y", fs({"base", "frame", "motor", "cover", "label"})),
                Variant("Z", fs({"base", "frame", "paint"}))]
    return Process(steps, variants, scrap_cost=50.0)


CELL = Cell(tools=fs({"driver"}))
X_DONE = {"base", "frame", "motor", "cover"}


def manager(target="X", done=None) -> SubtaskManager:
    return SubtaskManager(MainTask(toy(), target, set(X_DONE if done is None else done), CELL))


def sensor(name="sensor", variant="X2", **kw) -> FeatureChange:
    return FeatureChange(f"add {name}", variant, add_steps=(Step(name, name, 7, 6, requires=fs({"frame"})),), **kw)


# ------------------------------------------------------------------ a benign added feature
def test_benign_feature_forks_runs_and_merges():
    m = manager()
    sub = m.propose(sensor())
    assert sub.status == SubStatus.READY and not sub.blocking
    assert sub.undo == () and sub.forward == ("sensor",)
    m.run(sub)
    assert sub.status == SubStatus.COMPLETE
    rep = m.merge(sub)
    assert rep.merged, rep.reasons
    main = m.main
    assert main.target == "X2" and "sensor" in main.done and main.version == 1
    assert "sensor" in main.process.steps and set(main.process.variants) == {"X", "Y", "Z", "X2"}
    assert main.process.variants["X"] == toy().variants["X"]            # retention: others untouched


def test_main_is_untouched_until_the_merge():
    m = manager()
    before = (set(m.main.done), m.main.target, m.main.version, set(m.main.process.steps))
    sub = m.propose(sensor())
    m.run(sub)
    assert (set(m.main.done), m.main.target, m.main.version, set(m.main.process.steps)) == before
    assert "sensor" in sub.state and "sensor" not in m.main.done          # the fork has its own copy


# ------------------------------------------------------------------ a feature that sits under something built
def test_feature_under_a_built_cover_takes_the_cover_off_and_back():
    m = manager()
    ch = FeatureChange("gasket2", "X3", add_steps=(Step("gasket2", "gasket", 5, 4, requires=fs({"frame"}),
                                                       covered_by=fs({"cover"})),))
    sub = m.propose(ch)
    assert sub.status == SubStatus.READY
    assert sub.undo == ("cover",)
    assert sub.forward == ("gasket2", "cover")
    m.run(sub)
    assert m.merge(sub).merged
    assert m.main.done == X_DONE | {"gasket2"}


# ------------------------------------------------------------------ conflicts that block
def test_irreversible_step_in_the_way_blocks_the_subtask():
    m = manager("Z", {"base", "frame", "paint"})
    ch = FeatureChange("under paint", "Z2", add_steps=(Step("under", "under", 4, 3, requires=fs({"frame"}),
                                                           covered_by=fs({"paint"})),))
    sub = m.propose(ch)
    assert sub.status == SubStatus.BLOCKED
    assert any(c.kind == Kind.IRREVERSIBLE and c.blocking for c in sub.conflicts)
    with pytest.raises(ValueError):
        m.run(sub)
    assert not m.merge(sub).merged
    assert m.main.done == {"base", "frame", "paint"} and m.main.version == 0


def test_missing_tool_blocks():
    m = manager()
    ch = FeatureChange("laser", "X4", add_steps=(Step("laser", "laser", 5, 4, requires=fs({"frame"}), tool="laser"),))
    sub = m.propose(ch)
    assert sub.status == SubStatus.BLOCKED and any(c.kind == Kind.TOOL for c in sub.conflicts)


def test_id_collision_and_unknown_step_block():
    m = manager()
    assert m.propose(FeatureChange("dup", "V1", add_steps=(Step("frame", "again", 1, 1),))).status == SubStatus.BLOCKED
    sub = m.propose(FeatureChange("ghost", "V2", modify_steps={"ghost": {"forward_cost": 3.0}}))
    assert sub.status == SubStatus.BLOCKED and sub.conflicts[0].kind == Kind.UNKNOWN_STEP


def test_invalid_specification_blocks():
    m = manager()
    sub = m.propose(FeatureChange("bad", "V", add_steps=(Step("w", "w", 1, 1, requires=fs({"nothing"})),)))
    assert sub.status == SubStatus.BLOCKED and sub.conflicts[-1].kind == Kind.INVALID_SPEC
    assert m.rollback_plan(sub).status == Status.PROCEED                   # still able to say how to carry on


def test_unknown_base_variant_blocks():
    m = manager()
    sub = m.propose(sensor(base_variant="nope"))
    assert sub.status == SubStatus.BLOCKED and sub.conflicts[0].kind == Kind.UNKNOWN_VARIANT


# ------------------------------------------------------------------ modifying a shared step
def heavier_frame(shared_ok: bool) -> FeatureChange:
    return FeatureChange("heavier frame", "X5", modify_steps={"frame": {"forward_cost": 9.0}}, shared_ok=shared_ok)


def test_modifying_a_step_shared_with_other_variants_is_blocked_by_default():
    sub = manager().propose(heavier_frame(False))
    assert sub.status == SubStatus.BLOCKED
    assert any(c.kind == Kind.SHARED_STEP_MODIFIED for c in sub.conflicts)


def test_declared_shared_modification_reworks_what_was_built():
    m = manager()
    sub = m.propose(heavier_frame(True))
    assert sub.status == SubStatus.READY
    assert sub.rework == fs({"frame", "motor", "cover"})
    assert any(c.kind == Kind.REWORK and not c.blocking for c in sub.conflicts)
    assert sub.undo == ("cover", "motor", "frame")
    assert sub.forward == ("frame", "motor", "cover")
    m.run(sub)
    assert m.merge(sub).merged
    assert m.main.process.steps["frame"].forward_cost == 9.0
    assert m.main.done == X_DONE


def test_rework_blocked_when_a_dependent_cannot_be_undone():
    m = manager("Z", {"base", "frame", "paint"})
    sub = m.propose(FeatureChange("heavier frame", "Z3", modify_steps={"frame": {"forward_cost": 9.0}}, shared_ok=True))
    assert sub.status == SubStatus.BLOCKED
    assert any(c.kind == Kind.IRREVERSIBLE and "paint" in c.steps for c in sub.conflicts)


# ------------------------------------------------------------------ several subtasks
def test_two_subtasks_touching_the_same_step_conflict():
    m = manager()
    assert m.propose(sensor()).status == SubStatus.READY
    second = m.propose(sensor(variant="X9"))
    assert second.status == SubStatus.BLOCKED and any(c.kind == Kind.OVERLAP for c in second.conflicts)


def test_stale_subtask_is_refused_then_rebased_and_composes():
    m = manager()
    first = m.propose(sensor())
    second = m.propose(sensor("lamp", "X6"))
    assert first.status == second.status == SubStatus.READY
    m.run(first)
    assert m.merge(first).merged
    m.run(second)
    rep = m.merge(second)
    assert not rep.merged and "fresh" in rep.reasons and second.status == SubStatus.REJECTED
    third = m.rebase(second)
    assert third.base_version == 1 and third.status == SubStatus.READY
    assert third.undo == ()                                               # it builds on X2, so the sensor stays
    m.run(third)
    assert m.merge(third).merged
    assert m.main.done == X_DONE | {"sensor", "lamp"} and m.main.version == 2
    assert m.main.process.variants["X6"].required >= fs({"sensor", "lamp"})


# ------------------------------------------------------------------ failure, rejection, rollback
def test_failed_operation_leaves_main_alone_and_says_how_to_go_back():
    m = manager()
    ch = FeatureChange("gasket2", "X3", add_steps=(Step("gasket2", "gasket", 5, 4, requires=fs({"frame"}),
                                                       covered_by=fs({"cover"})),))
    sub = m.propose(ch)
    calls = []

    def failing(op, step, s):
        calls.append((op, step))
        return len(calls) < 2                                              # the cover comes off, then gasket2 fails

    m.run(sub, failing)
    assert sub.status == SubStatus.FAILED and calls == [("undo", "cover"), ("do", "gasket2")]
    assert not m.merge(sub).merged
    assert m.main.done == X_DONE and m.main.version == 0
    plan = m.rollback_plan(sub)                                            # workpiece has no cover; target X needs it
    assert plan.status == Status.PROCEED and plan.forward == ("cover",)


def test_extra_gate_can_veto_a_complete_subtask():
    m = manager()
    res = adapt(m, sensor(), perfect_executor, extra_gate=lambda proc, state: False)
    assert res.outcome == "rejected" and res.subtask.status == SubStatus.REJECTED
    assert m.main.version == 0 and "sensor" not in m.main.done
    assert res.rollback is not None


def test_adapt_one_call_paths():
    assert adapt(manager(), sensor()).outcome == "merged"
    assert adapt(manager(), FeatureChange("dup", "V", add_steps=(Step("frame", "f", 1, 1),))).outcome == "blocked"
    assert adapt(manager(), sensor(), lambda op, s, sub: False).outcome == "failed"


def test_drops_requirement_is_reported_but_does_not_block():
    m = manager()
    sub = m.propose(FeatureChange("no motor", "X7", exclude=fs({"motor"})))
    assert sub.status == SubStatus.READY
    assert any(c.kind == Kind.DROPS_REQUIREMENT and not c.blocking for c in sub.conflicts)
    assert sub.undo == ("cover", "motor")          # the cover sits over the motor, so it comes off first
    assert sub.forward == ("cover",)               # and goes back on; the motor is not rebuilt


# ------------------------------------------------------------------ property test on random processes
@pytest.mark.parametrize("seed", range(40))
def test_random_benign_features_always_merge_to_a_valid_state(seed):
    rng = random.Random(seed)
    p = random_process(rng, SynthConfig())
    goal = p.topo_order(p.goal("A"))
    done = set(goal[: rng.randint(0, len(goal))])
    tools = fs(s.tool for s in p.steps.values() if s.tool)
    m = SubtaskManager(MainTask(p, "A", done, Cell(tools=tools)))
    anchor = rng.choice(goal)
    new = Step("fx", "feature", 6, 5, requires=fs({anchor}))
    res = adapt(m, FeatureChange("fx", "A2", add_steps=(new,)))
    assert res.outcome == "merged", res.subtask.log
    assert m.main.process.is_valid_state(m.main.done)
    assert m.main.process.goal("A2") <= m.main.done
    assert m.main.process.variants["B"] == p.variants["B"]
