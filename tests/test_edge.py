"""Edge layer: latency model, risk-aware compute, success assumption, memory budget."""
import random

import pytest

from taskflux.edge import (Knobs, LatencyModel, MaxCompute, MinCompute, RiskAware, SuccessModel, TRAIN_PEAK_GB,
                           VramBudget, adapter_action, edge_report, op_seconds, plan_seconds, risk,
                           simulated_executor)
from taskflux.process import Step
from taskflux.subtask import FeatureChange, SubtaskManager
from tests.test_subtask import X_DONE, manager, sensor

fs = frozenset


def test_latency_model_is_monotone_and_close_to_the_measured_points():
    lm = LatencyModel()
    assert lm.slope > 0
    assert lm.chunk_s(10) > lm.chunk_s(6) > lm.chunk_s(4) > lm.chunk_s(1)
    assert abs(lm.chunk_s(10) - 1.179) < 0.12


def test_latency_model_from_csv_skips_rows_whose_clock_moved(tmp_path):
    path = tmp_path / "profile.csv"
    path.write_text(
        "status,factor,precision,num_steps,p50_ms,sm_clock_min_mhz,sm_clock_max_mhz\n"
        "ok,steps,fp16,10,1000,870,870\n"
        "ok,steps,fp16,4,600,870,870\n"
        "ok,steps,fp16,2,5000,210,870\n"          # clock dipped: must be ignored
        "ok,precision,fp16,10,9999,870,870\n"      # not the steps sweep
        "failed,steps,fp16,8,1,870,870\n", encoding="utf-8")
    lm = LatencyModel.from_csv(path)
    assert set(lm.points) == {4, 10}
    assert lm.chunk_s(2) == pytest.approx(0.6 - 2 * (0.4 / 6), abs=1e-6)


def test_risk_comes_from_what_the_process_already_records():
    assert risk(Step("a", "a", 1, 1), "do") == 0.0
    assert risk(Step("a", "a", 1, 0, irreversible=True), "do") == 1.0
    assert risk(Step("a", "a", 1, 1, covered_by=fs({"c"})), "do") == 0.5
    assert risk(Step("a", "a", 1, 1, tool="driver"), "do") == 0.4
    assert risk(Step("a", "a", 1, 5, undo_damage=0.3), "undo") == 1.0
    assert risk(Step("a", "a", 1, 5, undo_damage=0.05), "undo") == pytest.approx(0.25)


def test_policies_choose_steps():
    plain, hard = Step("a", "a", 1, 1), Step("b", "b", 1, 0, irreversible=True)
    assert MaxCompute().knobs("do", plain) == Knobs(10)
    assert MinCompute(4).knobs("do", hard) == Knobs(4)
    ra = RiskAware(10, 4, 0.4)
    assert ra.knobs("do", hard).steps == 10 and ra.knobs("do", plain).steps == 4


def test_success_assumption_falls_with_fewer_steps_and_more_for_risky_steps():
    sm = SuccessModel()
    plain, hard = Step("a", "a", 1, 1), Step("b", "b", 1, 0, irreversible=True)
    assert sm.p_do(plain, 10) == pytest.approx(sm.p_ref)
    assert sm.p_do(plain, 4) < sm.p_do(plain, 10)
    assert (sm.p_do(plain, 10) - sm.p_do(plain, 4)) < (sm.p_do(hard, 10) - sm.p_do(hard, 4))
    assert 0.0 <= sm.p_do(hard, 1) <= 1.0


def test_op_seconds_scales_only_the_model_share():
    lm = LatencyModel()
    st = Step("a", "a", 20, 10)
    assert op_seconds(st, "do", Knobs(4), lm, 0.0) == 20
    assert op_seconds(st, "do", Knobs(10), lm, 0.5) == pytest.approx(20)
    assert op_seconds(st, "do", Knobs(4), lm, 0.5) < 20


def heavy_subtask():
    m = manager()
    ch = FeatureChange("heavier frame", "X5", modify_steps={"frame": {"forward_cost": 9.0}}, shared_ok=True)
    return m, m.propose(ch)


def test_risk_aware_time_sits_between_min_and_max():
    m, sub = heavy_subtask()
    lm = LatencyModel()
    t_max = plan_seconds(sub, m, MaxCompute(), lm)
    t_min = plan_seconds(sub, m, MinCompute(4), lm)
    t_ra = plan_seconds(sub, m, RiskAware(10, 4, 0.4), lm)       # the motor step uses a tool, so it gets full compute
    assert t_max > t_ra > t_min


def test_simulated_executor_charges_time_and_can_fail():
    m, sub = heavy_subtask()
    lm = LatencyModel()
    ex, ledger = simulated_executor(random.Random(0), m, MaxCompute(), lm, SuccessModel(p_ref=1.0, d_max=0.0))
    m.run(sub, ex)
    assert sub.status.value == "complete"
    assert ledger.seconds == pytest.approx(plan_seconds(sub, m, MaxCompute(), lm))
    m2, sub2 = heavy_subtask()
    ex2, ledger2 = simulated_executor(random.Random(0), m2, MaxCompute(), lm, SuccessModel(p_ref=0.0, d_max=0.0))
    m2.run(sub2, ex2)
    assert sub2.status.value == "failed"
    # the three undos succeed (the success assumption only changes building); the first build then fails
    # after its retries (one attempt plus two retries)
    assert [r.op for r in ledger2.records] == ["undo", "undo", "undo", "do"]
    assert not ledger2.records[-1].ok and ledger2.records[-1].attempts == 3


def test_four_gb_gpu_holds_the_policy_and_adapters_but_cannot_train_one():
    b = VramBudget(total_gb=4.0)
    assert b.usable_gb == pytest.approx(3.5)
    assert b.fits("fp16", 1) and b.fits("fp32", 1)
    assert b.max_adapters("fp16") >= 10
    assert not b.can_train_locally()
    assert TRAIN_PEAK_GB > b.usable_gb
    assert VramBudget(total_gb=8.0).can_train_locally()


def test_adapter_action_depends_on_the_budget():
    assert adapter_action([], VramBudget(4.0))["action"] == "none"
    assert adapter_action(["laser_mark"], VramBudget(4.0))["action"] == "offload_train"
    assert adapter_action(["laser_mark"], VramBudget(16.0))["action"] == "train_local"


def test_edge_report_names_new_skills_and_the_memory_decision():
    m = manager()
    sub = m.propose(sensor())
    rep = edge_report(m, sub, RiskAware(), LatencyModel(), VramBudget(4.0))
    assert rep["status"] == "ready" and rep["vram_fits"] is True
    assert rep["adapter"]["action"] == "offload_train" and rep["adapter"]["skills"] == ["sensor"]
    assert rep["est_seconds"] > 0
    known = edge_report(m, sub, RiskAware(), LatencyModel(), VramBudget(4.0), known_skills={"sensor"})
    assert known["adapter"]["action"] == "none"
