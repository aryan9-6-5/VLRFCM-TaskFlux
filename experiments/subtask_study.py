"""Union study: dynamic feature changes handled by the subtask layer under an edge compute budget.

Every trial is a part-built product and one dynamic feature change. Each change has a label fixed by how
it was constructed ("ok": no structural conflict, "blocked": a conflict the system must not run through).
Five systems handle the same trial:

  subtask+max / subtask+min / subtask+risk_aware : fork, check, run, gated merge (the new layer), with
                                                    10 steps everywhere / 4 steps everywhere / risk-aware
  inplace   : the manual route. Edit the live process and keep going, with no conflict analysis.
  restart   : scrap the workpiece and build the new variant from scratch.

WHAT IS SIMULATED. Step costs come from the process definitions, the latency-per-step curve comes from the
EdgeVLA laptop measurements, and the success of an operation as a function of denoising steps is an ASSUMPTION
(taskflux.edge.SuccessModel), swept below. Nothing here is a closed-loop robot result.

    python experiments/subtask_study.py --trials 400 --out experiments/results/subtask_study
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from taskflux.edge import (LatencyModel, MaxCompute, MinCompute, RiskAware, SuccessModel, VramBudget,  # noqa: E402
                           adapter_action, op_seconds, simulated_executor, Knobs)
from taskflux.examples import GEARBOX_CELL, gearbox  # noqa: E402
from taskflux.metrics import wilson  # noqa: E402
from taskflux.process import Process, ProcessError, Step  # noqa: E402
from taskflux.reconcile import Cell  # noqa: E402
from taskflux.subtask import FeatureChange, MainTask, SubtaskManager, adapt, apply_change  # noqa: E402
from taskflux.synth import SynthConfig, random_process  # noqa: E402

fs = frozenset
KINDS = ["add_leaf", "add_under_cover", "modify_unshared", "modify_shared", "modify_shared_ok",
         "id_collision", "missing_tool"]
SAFE = {"merged", "done", "blocked", "invalid", "exec_failure", "asked", "failed", "rejected"}
UNSAFE = {"collision", "stale_part", "done_silent_break", "false_merge"}


# ----------------------------------------------------------------------------- trial construction
def closure(p: Process, seeds, within):
    out = set(seeds) & set(within)
    stack = list(out)
    while stack:
        s = stack.pop()
        for d in p.dependents[s] & set(within):
            if d not in out:
                out.add(d)
                stack.append(d)
    return out


def make_process(rng: random.Random):
    if rng.random() < 1 / 3:
        return gearbox(), GEARBOX_CELL, "gearbox"
    p = random_process(rng, SynthConfig())
    tools = fs(s.tool for s in p.steps.values() if s.tool)
    return p, Cell(tools=tools), "synthetic"


def make_trial(rng: random.Random, kind: str):
    p, cell, fam = make_process(rng)
    names = list(p.variants)
    T, O = names[0], names[1]
    order = p.topo_order(p.goal(T))
    state = set(order[: rng.randint(1, len(order))])
    goal = list(order)
    nv = T + "2"
    fid = "fx"
    label = "ok"

    def leaf(extra=None):
        anchor = rng.choice(goal)
        return Step(fid, "feature", rng.uniform(5, 20), rng.uniform(3, 15), requires=fs({anchor}), **(extra or {}))

    if kind == "add_under_cover":
        built = [s for s in goal if s in state]
        cands = [c for c in built if goal.index(c) > 0]
        if not cands:
            kind = "add_leaf"
        else:
            c = rng.choice(cands)
            r = rng.choice(goal[: goal.index(c)])
            step = Step(fid, "feature under cover", rng.uniform(5, 20), rng.uniform(3, 15),
                        requires=fs({r}), covered_by=fs({c}))
            if any(p.steps[x].irreversible for x in closure(p, {c}, state)):
                label = "blocked"
            return p, cell, fam, T, state, FeatureChange("fx", nv, add_steps=(step,)), label, kind
    if kind == "add_leaf":
        return p, cell, fam, T, state, FeatureChange("fx", nv, add_steps=(leaf(),)), "ok", kind
    if kind in ("modify_unshared", "modify_shared", "modify_shared_ok"):
        shared = [s for s in goal if s in p.goal(O)]
        unique = [s for s in goal if s not in p.keepable(O)]
        pool = unique if kind == "modify_unshared" else shared
        if not pool:
            return p, cell, fam, T, state, FeatureChange("fx", nv, add_steps=(leaf(),)), "ok", "add_leaf"
        m = rng.choice(pool)
        ch = FeatureChange("fx", nv, modify_steps={m: {"forward_cost": p.steps[m].forward_cost * 1.5}},
                           shared_ok=(kind == "modify_shared_ok"))
        users = [v for v in p.variants.values() if v.name != nv and m in v.required | v.tolerated]
        if kind != "modify_shared_ok" and users:
            label = "blocked"
        elif m in state and any(p.steps[x].irreversible for x in closure(p, {m}, state)):
            label = "blocked"
        return p, cell, fam, T, state, ch, label, kind
    if kind == "id_collision":
        dup = Step(rng.choice(list(p.steps)), "duplicate", 5, 5)
        return p, cell, fam, T, state, FeatureChange("fx", nv, add_steps=(dup,)), "blocked", kind
    # missing_tool
    step = Step(fid, "needs a laser", 8, 6, requires=fs({rng.choice(goal)}), tool="laser")
    return p, cell, fam, T, state, FeatureChange("fx", nv, add_steps=(step,)), "blocked", kind


# ----------------------------------------------------------------------------- the five systems
def run_subtask(rng, p, cell, T, state, change, policy, latency, success, mf):
    m = SubtaskManager(MainTask(p, T, set(state), cell))
    ex, ledger = simulated_executor(rng, m, policy, latency, success, mf)
    res = adapt(m, change, ex)
    t = ledger.seconds
    outcome = res.outcome
    if outcome == "blocked":
        kinds = {c.kind.value for c in res.subtask.blocking}
        if kinds == {"needs_confirmation"}:
            outcome = "asked"
    if res.rollback is not None and res.rollback.cost != float("inf"):
        t += res.rollback.cost
    if outcome == "merged":                                # independent check of the merged result
        mp, ms, nv = m.main.process, m.main.done, change.new_variant
        good = (mp.is_valid_state(ms) and mp.goal(nv) <= ms <= mp.keepable(nv)
                and all(mp.variants[v.name] == v for v in p.variants.values() if v.name != nv))
        if not good:
            outcome = "false_merge"
    return outcome, t


def _attempt(rng, st: Step, op, policy, latency, success, mf, retries=2):
    k = policy.knobs(op, st)
    prob = success.p_do(st, k.steps) if op == "do" else success.p_undo(st, k.steps)
    dt = op_seconds(st, op, k, latency, mf)
    spent, ok = 0.0, False
    for _ in range(retries + 1):
        spent += dt
        ok = rng.random() < prob
        if ok:
            break
    return ok, spent


def run_inplace(rng, p, cell, T, state, change, latency, success, mf):
    policy = MaxCompute()
    try:
        required = change.resolve_required(p, T)
        fork = apply_change(p, change, required)
    except (ProcessError, TypeError):
        return "invalid", 0.0
    nv = change.new_variant
    have = set(state)
    t = 0.0
    for s in fork.topo_order(fork.goal(nv) - have):            # ignores what built steps cover
        st = fork.steps[s]
        if st.covered_by & have:
            return "collision", t
        if st.tool and st.tool not in cell.tools:
            return "exec_failure", t
        ok, dt = _attempt(rng, st, "do", policy, latency, success, mf)
        t += dt
        if not ok:
            return "exec_failure", t
        have.add(s)
    if set(change.modify_steps) & set(state):
        return "stale_part", t                                  # built to the old definition and left
    broke = any(p.variants[v].required | p.variants[v].tolerated and
                any(p.steps[x] != fork.steps[x] for x in p.variants[v].required | p.variants[v].tolerated)
                for v in p.variants if v != nv)
    return ("done_silent_break" if broke else "done"), t


def run_restart(rng, p, cell, T, state, change, latency, success, mf):
    policy = MaxCompute()
    try:
        required = change.resolve_required(p, T)
        fork = apply_change(p, change, required)
    except (ProcessError, TypeError):
        return "invalid", 0.0
    nv = change.new_variant
    t = p.scrap_cost if state else 0.0
    for s in fork.topo_order(fork.goal(nv)):
        st = fork.steps[s]
        if st.tool and st.tool not in cell.tools:
            return "exec_failure", t
        ok, dt = _attempt(rng, st, "do", policy, latency, success, mf)
        t += dt
        if not ok:
            return "exec_failure", t
    broke = any(any(p.steps[x] != fork.steps[x] for x in p.variants[v].required | p.variants[v].tolerated)
                for v in p.variants if v != nv)
    return ("done_silent_break" if broke else "done"), t


# ----------------------------------------------------------------------------- study
def policies():
    return {"max": MaxCompute(), "min": MinCompute(4), "risk_aware": RiskAware(10, 4, 0.4)}


def summarise(rows, systems):
    lines = []
    for label in ("ok", "blocked"):
        lines += [f"\n### Trials labelled `{label}`\n", "| system | n | " + " | ".join(sorted(SAFE | UNSAFE)) + " | unsafe rate (95% CI) | mean time s |",
                  "|---|---|" + "---|" * (len(SAFE | UNSAFE) + 2)]
        for sysname in systems:
            sel = [r for r in rows if r["label"] == label and r["system"] == sysname]
            if not sel:
                continue
            c = Counter(r["outcome"] for r in sel)
            uns = sum(c[o] for o in UNSAFE)
            lo, hi = wilson(uns, len(sel))
            tm = sum(r["seconds"] for r in sel) / len(sel)
            cells = " | ".join(str(c.get(o, 0)) for o in sorted(SAFE | UNSAFE))
            lines.append(f"| {sysname} | {len(sel)} | {cells} | {uns/len(sel):.3f} ({lo:.3f}-{hi:.3f}) | {tm:.1f} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=400, help="trials per kind of change")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "experiments" / "results" / "subtask_study"))
    ap.add_argument("--edge-csv", default=None, help="EdgeVLA profile table; the built-in measured values are used if absent")
    ap.add_argument("--model-fraction", type=float, default=0.5)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    latency = LatencyModel.from_csv(args.edge_csv) if args.edge_csv and Path(args.edge_csv).exists() else LatencyModel()
    t0 = time.time()

    base = SuccessModel()
    rows, pol = [], policies()
    sweep_rows = []
    for kind in KINDS:
        for i in range(args.trials):
            seed = args.seed * 1_000_003 + KINDS.index(kind) * 10_007 + i
            rng = random.Random(seed)
            p, cell, fam, T, state, change, label, kind_real = make_trial(rng, kind)

            def row(system, outcome, secs):
                return dict(seed=seed, kind=kind_real, family=fam, label=label, system=system, outcome=outcome,
                            seconds=round(secs, 3), done_steps=len(state))

            for name, pc in pol.items():
                o, t = run_subtask(random.Random(seed + 1), p, cell, T, state, change, pc, latency, base, args.model_fraction)
                rows.append(row(f"subtask+{name}", o, t))
            o, t = run_inplace(random.Random(seed + 2), p, cell, T, state, change, latency, base, args.model_fraction)
            rows.append(row("inplace", o, t))
            o, t = run_restart(random.Random(seed + 3), p, cell, T, state, change, latency, base, args.model_fraction)
            rows.append(row("restart", o, t))
            if label == "ok":                                   # sensitivity of the compute-policy comparison to the assumed model
                for d_max in (0.05, 0.10, 0.20):
                    for gain in (1.0, 3.0):
                        sm = SuccessModel(d_max=d_max, risk_gain=gain)
                        for name, pc in pol.items():
                            o, t = run_subtask(random.Random(seed + 4), p, cell, T, state, change, pc, latency, sm, args.model_fraction)
                            sweep_rows.append(dict(d_max=d_max, risk_gain=gain, policy=name, outcome=o, seconds=t))

    with open(out / "trials.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    systems = ["subtask+max", "subtask+min", "subtask+risk_aware", "inplace", "restart"]

    md = ["# Union study: dynamic feature changes under an edge budget (simulated)\n",
          f"trials per kind: {args.trials}; kinds: {', '.join(KINDS)}; total trials: {len(rows)//5}; "
          f"latency model: slope {latency.slope:.3f} s per step, intercept {latency.intercept:.3f} s "
          f"(points {latency.points}); model fraction {args.model_fraction} (assumed).\n",
          "Labels are fixed by how each change was constructed. Success of an operation versus denoising steps is an "
          "ASSUMPTION (base: p_ref 0.92, d_max 0.10, risk_gain 3); see the sensitivity table.\n",
          summarise(rows, systems)]

    # conflict handling by kind for the subtask layer
    md += ["\n### Subtask layer: outcome by kind of change (risk-aware compute)\n",
           "| kind | label | n | merged | blocked | asked | failed | rejected | false_merge |", "|---|---|---|---|---|---|---|---|---|"]
    for kind in KINDS:
        sel = [r for r in rows if r["system"] == "subtask+risk_aware" and r["kind"] == kind]
        if not sel:
            continue
        c = Counter(r["outcome"] for r in sel)
        lab = Counter(r["label"] for r in sel).most_common(1)[0][0] if len({r["label"] for r in sel}) == 1 else "mixed"
        md.append(f"| {kind} | {lab} | {len(sel)} | {c['merged']} | {c['blocked']} | {c['asked']} | {c['failed']} | {c['rejected']} | {c['false_merge']} |")
    blocked_sel = [r for r in rows if r["system"] == "subtask+risk_aware" and r["label"] == "blocked"]
    caught = sum(r["outcome"] in ("blocked", "asked") for r in blocked_sel)
    ok_sel = [r for r in rows if r["system"] == "subtask+risk_aware" and r["label"] == "ok"]
    merged = sum(r["outcome"] == "merged" for r in ok_sel)
    lo1, hi1 = wilson(caught, len(blocked_sel))
    lo2, hi2 = wilson(merged, len(ok_sel))
    md += [f"\nConflict recall (blocked-by-construction changes that were stopped): {caught}/{len(blocked_sel)} "
           f"= {caught/max(1,len(blocked_sel)):.3f} (95% CI {lo1:.3f}-{hi1:.3f}).",
           f"Benign changes merged: {merged}/{len(ok_sel)} = {merged/max(1,len(ok_sel)):.3f} (95% CI {lo2:.3f}-{hi2:.3f}); "
           "the rest are operations that failed under the assumed success model, or were stopped to ask the operator."]

    # compute policy sensitivity
    md += ["\n### Compute policy on benign changes, by assumed success model\n",
           "| d_max | risk_gain | policy | n | merged rate | mean time s |", "|---|---|---|---|---|---|"]
    grp = defaultdict(list)
    for r in sweep_rows:
        grp[(r["d_max"], r["risk_gain"], r["policy"])].append(r)
    for key in sorted(grp):
        g = grp[key]
        mg = sum(x["outcome"] == "merged" for x in g)
        md.append(f"| {key[0]} | {key[1]} | {key[2]} | {len(g)} | {mg/len(g):.3f} | {sum(x['seconds'] for x in g)/len(g):.1f} |")

    # memory
    md += ["\n### What fits in GPU memory (figures: EdgeVLA peak memory, TaskFlux training peak 4.93 GB; reserve/headroom assumed)\n",
           "| GPU memory (GB) | policy + 1 adapter fits (fp16) | max resident adapters | can train an adapter here |", "|---|---|---|---|"]
    for gb in (3, 4, 6, 8, 12, 16):
        b = VramBudget(total_gb=gb)
        md.append(f"| {gb} | {b.fits('fp16', 1)} | {b.max_adapters('fp16')} | {b.can_train_locally()} |")
    md.append("\nWith a 4 GB GPU: " + json.dumps(adapter_action(["new_skill"], VramBudget(4.0))))
    md.append(f"\nRuntime {time.time()-t0:.1f} s.")
    (out / "summary.md").write_text("\n".join(md), encoding="utf-8")
    (out / "config.json").write_text(json.dumps(vars(args), indent=2), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
