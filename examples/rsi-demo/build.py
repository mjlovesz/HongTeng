#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 RSI 演示项目，并生成离线 web。

    python -I examples/rsi-demo/build.py

演示数据由 engine/fixtures.py 的假服务产生，是示例量级，不是实测。
演示项目放在本目录下：
  project/   contract.yaml、state.db、trials/
  tasks/     密封载荷
  skill/     共享经验库和发布表（不含 engine 副本）
  heads/     事件日志末条记录
  web/       生成的离线页面

这个脚本只用来给人看页面长什么样。真实项目由 engine/cli.py 驱动。
"""
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / ".agents" / "skills" / "SixAgents"))

from engine import fixtures as F  # noqa: E402
from engine import flow  # noqa: E402
from engine import proposals  # noqa: E402
from engine import render  # noqa: E402
from engine import util  # noqa: E402
from engine import webview  # noqa: E402
from engine.tests.helper import lease_of, run_final, run_to_adoption  # noqa: E402


CONTRACT = F.base_contract(
    contract_id="rsi_demo_20261204",
    goal={"primary": "ttft_ms", "sla": {"tpot_ms": 11.5, "ttft_ms": 450}, "targets": {"ttft_ms": 300}},
)


def _clean():
    for name in ("project", "tasks", "skill", "heads", "web"):
        shutil.rmtree(HERE / name, ignore_errors=True)


def _second_experiment(ctx):
    """一个没收益的实验：预期图模式收益，结果 TTFT 回到 341，裁定理论问题。"""
    cand = F.candidate(
        generator="operators", title="只融合 RMSNorm 算子",
        mechanism_key="operators.fuse_rmsnorm", params_key="fuse=rmsnorm",
        assumption_keys=["decode_bound"], cost_tier="high",
        expected={"ttft_ms": {"baseline": 334.9, "range": [300, 310], "upper": 305,
                              "basis": "算子耗时下界推算"}, "tpot_ms": {"range": [10.8, 12.0], "basis": "基线波动"}},
    )
    t = F.to_execute(ctx, cand=cand)
    run = F.run_record(ctx, lease_of(ctx, t["ref"]),
                       F.trial_conditions(ctx.trial_dir(t["ref"]), ttft=341.0),
                       steps=["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"])
    r = F.submit_run(ctx, t, run)
    assert r["ok"], r
    exp = F.experience_entry(kind="pitfall",
                             statement="只融合 RMSNorm 时，算子省下的时间被图前准备吃掉，端到端没有收益",
                             evidence=["trials/%s/prof" % t["ref"]])
    F.close_trial(ctx, adopt=False, attribution="theory", experiences=[exp])
    return t["ref"]


def _duplicate(ctx):
    """重复提案：准入阶段就被去重键挡住，记一条否决原因。"""
    n = flow.next_task(ctx)
    assert n["kind"] == "propose", n
    F.write(ctx.root / n["output"]["path"], [F.candidate()])
    r = flow.submit(ctx, n["task_id"])
    assert r["ok"], r


def main() -> int:
    _clean()
    (HERE / "heads").mkdir()
    (HERE / "skill").mkdir()
    util.set_chain_key(b"sixagents-rsi-demo")
    util.set_head_dir(HERE / "heads")
    ctx = F.new_project(HERE / "project", CONTRACT, skill_dir=HERE / "skill", tasks_root=HERE / "tasks")
    ctx.self_test = True  # 演示契约不做评测器审计
    try:
        with F.FakeService() as svc:
            F.setup(ctx, "demo-human")
            F.run_baseline(ctx, svc)
            first = run_to_adoption(ctx)
            _second_experiment(ctx)
            _duplicate(ctx)

        flow.request_stop(ctx, "demo-human", "演示项目：内环到此收口")
        with F.FakeService() as svc:
            r = run_final(ctx, svc)
            assert r["ok"] and r["result"]["eligible"], r

        n = flow.next_task(ctx)
        assert n["kind"] == "distill", n
        xid = ctx.reg.one("SELECT experience_id FROM experiences WHERE status='valid' ORDER BY rowid LIMIT 1")["experience_id"]
        props = [
            {"layer": "L1", "target": xid, "change": "add",
             "diff": "估图模式的收益前，先把图前准备按来源拆开，再判断算子融合能不能穿透到端到端",
             "claim": {"metric": "calibration_error", "expected": "down"}, "evidence": [xid]},
            {"layer": "L2", "target": "strategies/ranking.yaml", "change": "edit",
             "diff": '{"gain": 0.8}', "claim": {"metric": "adoption_rate", "expected": "up"},
             "evidence": [first]},
        ]
        F.write(ctx.root / n["output"]["path"], props)
        r = flow.submit(ctx, n["task_id"])
        assert r["ok"], r

        flow.next_task(ctx)  # awaiting_human_approval
        for pid in ("p001", "p002"):
            proposals.approve(ctx, pid, "demo-human")
            proposals.release(ctx, pid, "demo-human")
        final = flow.next_task(ctx)
        assert final["reason"] == "project_complete", final

        render.render(ctx)
        webview.render_web(ctx, "web")
        print("演示项目：", HERE / "project")
        print("页面：", HERE / "project" / "web" / "index.html")
        print("说明：数据由 fixtures 生成，不是实测。")
        return 0
    finally:
        ctx.close()
        util.set_head_dir(None)


if __name__ == "__main__":
    sys.exit(main())
