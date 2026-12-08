#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 RSI 演示项目，并生成离线 web。

    python -I examples/rsi-demo/build.py

演示数据由 engine/fixtures.py 的假服务产生，是示例量级，不是实测。
演示项目放在本目录下：
  project/   contract.yaml、state.db、trials/、dialog/、reports/
  tasks/     密封载荷
  skill/     共享经验库和发布表（不含 engine 副本）
  heads/     事件日志末条记录
  web/       生成的离线页面

内环走四轮，把新流程里的几种情况都演一遍：
  第 1 轮  一个实验，符合预期，采纳
  第 2 轮  一个实验，没效果，归因为理论问题
  第 3 轮  同一个方向、两个递进的实验：一个被 Reviewer 微调后续时后采纳；
           另一个跑偏，被 Reviewer 叫停并释放卡
  第 4 轮  一条重复提案被挡在准入；另一条方案被评审拒绝

这个脚本只用来给人看页面长什么样。真实项目由 engine/cli.py 驱动。
"""
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / ".agents" / "skills" / "HongTeng"))

from engine import dialog  # noqa: E402
from engine import experience as exp_mod  # noqa: E402
from engine import fixtures as F  # noqa: E402
from engine import flow  # noqa: E402
from engine import proposals  # noqa: E402
from engine import render  # noqa: E402
from engine import util  # noqa: E402
from engine import webview  # noqa: E402
from engine.tests.helper import good_run, lease_of, run_final  # noqa: E402


CONTRACT = F.base_contract(
    contract_id="rsi_demo_20261204",
    goal={"primary": "ttft_ms", "sla": {"tpot_ms": 11.5, "ttft_ms": 450}, "targets": {"ttft_ms": 300}},
)
COMM_DIRECTION = "通信：把 decode 阶段的 all2all 和计算重叠"


def _clean():
    for name in ("project", "tasks", "skill", "heads", "web"):
        shutil.rmtree(HERE / name, ignore_errors=True)


def _say(ctx, room, frm, kind, text, to=None, decision=None):
    """往对话房间记一条消息，就像子代理经 MCP 发的那样。"""
    msg = {"from": frm, "kind": kind, "text": text}
    if to:
        msg["to"] = to
    if decision:
        msg["decision"] = decision
    dialog.append(ctx.root, room, msg)


def _submit(ctx, n, obj):
    F.write(ctx.root / n["output"]["path"], obj)
    r = flow.submit(ctx, n["task_id"])
    assert r["ok"], r
    return r


def _cand(title, mechanism, params, assumptions, lo, hi, upper, basis):
    return F.candidate(
        title=title, mechanism_key=mechanism, params_key=params, assumption_keys=assumptions,
        expected={"ttft_ms": {"baseline": 334.9, "range": [lo, hi], "upper": upper, "basis": basis},
                  "tpot_ms": {"range": [10.8, 12.0], "basis": "基线波动范围"}})


def _propose(ctx, items):
    """这一轮的提案任务：路上把 SE 整体分析交掉，再交提案。返回准入的试次编号。"""
    n = F.round_openers(ctx)
    assert n["kind"] == "propose", n
    return [x["trial_id"] for x in _submit(ctx, n, items)["result"]["admitted"]]


def _close(ctx, summary, adopt, attribution, narrative, summary_ok=True):
    """FO 交实验总结 → SE 交评估（经验逐条判收）→ 引擎归档。"""
    n = flow.next_task(ctx)
    assert n["kind"] == "summarize", n
    ids = _submit(ctx, n, summary)["result"]["experiences"]
    n = flow.next_task(ctx)
    assert n["kind"] == "verdict", n
    doc = F.verdict_doc(adopt, attribution, summary_ids=ids, summary_ok=summary_ok,
                        verdicts=[{"experience_id": i, "accept": True, "note": "结论能对上 prof，收下"} for i in ids])
    _submit(ctx, n, dict(doc, narrative=narrative))
    flow.next_task(ctx)


def _track(ctx, tid, doc, lease_minutes=30):
    """到了跟踪的点：Reviewer 交一次进展跟踪。doc 里不写 reviewer，这里补。"""
    ctx.reg.run("UPDATE leases SET granted_at=? WHERE trial_id=? AND status='active'", F.iso(lease_minutes), tid)
    ctx.reg.run("UPDATE tasks SET issued_at=? WHERE status='issued' AND kind='execute' AND ref=?", F.iso(31), tid)
    n = flow.next_task(ctx)
    assert (n["kind"], n["ref"]) == ("track", tid), n
    _submit(ctx, n, dict(doc, reviewer="reviewer"))


def _prep_handlers(ctx):
    """评审通过之后的几步：排序、实现、启动服务。"""
    return {"order": lambda n: _submit(ctx, n, F.order_doc(n)),
            "implement": lambda n: _submit(ctx, n, F.implement_rec()),
            "deploy": lambda n: _submit(ctx, n, F.deploy_rec(ctx, n["ref"]))}


def _walk(ctx, done, handlers):
    """连着跑 next，按任务类型交输出，直到 done(任务) 为真。handlers 里没有的类型就是走错了。"""
    for _ in range(40):
        n = flow.next_task(ctx)
        if done(n):
            return n
        assert n["kind"] in handlers, n
        handlers[n["kind"]](n)
    raise AssertionError("走不到目的地")


def _baseline_dialog(ctx):
    """立项停点前：SE 审基线，提一个要补测的场景；人拍板。"""
    _say(ctx, "baseline", "Strategist", "note",
         "基线审批：口径和契约一致，波动 ±1.5%，工作点并发 8。TTFT 334.9 ms、TPOT 11.2 ms，都在 SLA 里。")
    _say(ctx, "baseline", "Strategist", "suggestion", to="Executor",
         text="补测一个场景：前缀缓存命中率 0%、并发 16，看 miss 时的 TTFT。只改测试条件，不动启动参数。")
    _say(ctx, "baseline", "demo-human", "decision", "同意补测这一个场景；立项通过。", decision="accept")


def _adopted_experiment(ctx):
    """第 1 轮：图模式改为分段捕获。符合预期，采纳。"""
    t = F.to_execute(ctx)
    tid = t["ref"]
    _say(ctx, tid, "Strategist", "se_report", to="FO（vllm）",
         text="第 1 轮 SE 整体分析：decode 计算 61%、空泡 17%、通信 12%。报告在 reports/SE整体分析_r1.md，先做图模式。")
    _say(ctx, tid, "FO（vllm）", "note", to="Executor",
         text="服务起在 http://127.0.0.1:8000/v1，图模式 piecewise。可以发请求了。")
    r = F.submit_run(ctx, t, good_run(ctx, t))
    assert r["ok"] and r["result"]["eligible"], r
    _say(ctx, tid, "Executor", "exec_result", to="FO（vllm）",
         text="测量交回：TTFT 310 ms，TPOT 11.2 ms，12 轮正式测量。运行记录在 trials/%s/run/run.yaml" % tid)
    _close(ctx, F.summary_doc(
        ctx, tid, narrative="图前准备从 33 ms 降到 11 ms，TTFT 从 334.9 降到 310 ms，落在预期区间 305 到 315",
        analysis="host prof 里图前准备的算子下发被图捕获吸收，和预期一致：省下 22 ms，是预估的八成。",
        evidence=["trials/%s/prof/host_summary.md" % tid, "trials/%s/run/run.yaml" % tid],
        experiences=[F.experience_entry(statement="估图模式的收益前，先把图前准备按来源拆开",
                                        evidence=["trials/%s/prof/host_summary.md" % tid])]),
           True, "consistent", "总结合理：省下的时间和 host prof 对得上。采纳，champion 切到 t002。")
    return tid


def _theory_experiment(ctx):
    """第 2 轮：只融合 RMSNorm 算子。没效果，归因为理论问题。"""
    cand = _cand("只融合 RMSNorm 算子", "operators.fuse_rmsnorm", "fuse=rmsnorm", ["decode_bound"], 300, 310, 305,
                 "算子耗时下界推算")
    t = F.to_execute(ctx, cand=cand)
    tid = t["ref"]
    _say(ctx, tid, "Reviewer", "question", to="FO（vllm）", text="预期 300 到 310 的依据是什么？")
    _say(ctx, tid, "FO 对话分身（vllm）", "answer", to="Reviewer",
         text="算子耗时下界：RMSNorm 占 decode 计算的 9%，融合后省一半。")
    r = F.submit_run(ctx, t, good_run(ctx, t, ttft=341.0))
    assert r["ok"], r
    _close(ctx, F.summary_doc(
        ctx, tid, outcome="no_effect", narrative="只融合 RMSNorm，TTFT 回到 341 ms，没有收益，比基线还差 6 ms",
        analysis="和预期不一致的原因：只看了算子耗时下界，没算图捕获的代价。融合后图要重新捕获，前 20 轮都在重编译，"
                 "省下的 3 ms 被图前准备多出的 4 ms 吃掉。",
        evidence=["trials/%s/prof/host_summary.md" % tid, "trials/%s/run/run.yaml" % tid],
        experiences=[F.experience_entry(
            kind="pitfall", statement="只融合 RMSNorm 时，算子省下的时间被图重新捕获吃掉，端到端没有收益",
            evidence=["trials/%s/prof" % tid])]),
           False, "theory", "总结合理。假设 decode_bound 被数据否定：瓶颈不在算子，在图捕获。不采纳，记入已证伪集。")


def _adjusted_and_stopped(ctx):
    """第 3 轮：同一个方向、两个递进的实验。前一个被微调后续时采纳，后一个跑偏被叫停。"""
    c3 = _cand("分段捕获，预热加到 200 轮", "graph_mode.piecewise_warmup", "graph_mode=prefill+decode;warmup=200",
               ["warmup_short"], 305, 315, 301, "图前准备 33 ms 占 9.9%，预期拿到六到九成")
    c4 = _cand("整图捕获，预热加到 400 轮", "graph_mode.full_warmup", "graph_mode=full;warmup=400",
               ["warmup_short", "full_graph_supported"], 296, 306, 292, "整图比分段再少一次图切换")
    adjusted, stopped = _propose(ctx, [F.proposal(ctx, c3), F.proposal(ctx, c4)])
    seen = []

    def review(n):
        if n["ref"] == adjusted and not seen:
            seen.append(n["ref"])
            _say(ctx, adjusted, "Reviewer", "question", to="FO（vllm）",
                 text="预期 305 到 315 的依据是什么？基线 prof 里通信占 12%。")
            _say(ctx, adjusted, "FO 对话分身（vllm）", "answer", to="Reviewer",
                 text="按图前准备 33 ms 的六到九成估的，通信没算进去：加长预热后前 20 轮的通信会被放大。")
            _say(ctx, adjusted, "Reviewer", "suggestion", to="FO（vllm）",
                 text="预期区间收窄到 322 到 330，依据里写上通信的占比。其余不动。")
            _submit(ctx, n, {"decision": "adjust", "reviewer": "reviewer",
                             "comments": "预期区间 305 到 315 没有依据：基线 prof 里通信占 12%，加长预热会放大它。收窄到 322 到 330。"})
            return
        _say(ctx, n["ref"], "Reviewer", "decision", "方案逻辑清楚，可以上机。", decision="accept")
        _submit(ctx, n, F.review_doc("approve", "机制、预期、验收标准对得上，可以上机"))

    handlers = _prep_handlers(ctx)
    handlers["review_card"] = review
    handlers["execute"] = lambda n: None  # 另一个实验也拿到卡、测量任务在途：不交它，先处理 adjusted
    handlers["plan_card"] = lambda n: _submit(ctx, n, F.card(
        ctx, expected={"ttft_ms": {"range": [322, 330], "upper": 318, "basis": "通信占 decode 的 12%，预期拿到一半"},
                       "tpot_ms": {"range": [10.8, 12.0], "basis": "基线波动范围"}}))
    t = _walk(ctx, lambda n: n["kind"] == "execute" and n["ref"] == adjusted, handlers)

    _say(ctx, adjusted, "FO（vllm）", "note", to="Executor",
         text="服务起在 http://127.0.0.1:8000/v1，piecewise 加 200 轮预热。还差最后一轮 sweep。")
    _say(ctx, adjusted, "Reviewer", "question", to="FO（vllm）", text="做到哪一步了？方向和实验卡一致吗？")
    _say(ctx, adjusted, "FO（vllm）", "answer", to="Reviewer", text="在跑最后一轮 sweep。只动了预热轮数和图模式，别的没动。")
    _track(ctx, adjusted, {"decision": "continue", "comments": "在轨，快做完了，有希望。批的 30 分钟不够，续 10 分钟。",
                           "extend_minutes": 10}, lease_minutes=22)
    t = _walk(ctx, lambda n: n["kind"] == "execute" and n["ref"] == adjusted, handlers)  # 测量任务还在途，交回它
    run = F.run_record(ctx, lease_of(ctx, adjusted), F.trial_conditions(ctx.trial_dir(adjusted), ttft=326.0), minutes=24)
    r = F.submit_run(ctx, t, run)
    assert r["ok"] and r["result"]["eligible"], r
    _close(ctx, F.summary_doc(
        ctx, adjusted, narrative="预热 200 轮后 TTFT 326 ms，落在调整后的区间 322 到 330，比基线快 8.8 ms",
        analysis="和调整后的预期一致。原估 305 到 315 偏乐观：预热加长后，前 20 轮的通信没有被图吸收，吃掉约 15 ms。",
        evidence=["trials/%s/prof/host_summary.md" % adjusted, "trials/%s/run/run.yaml" % adjusted],
        experiences=[F.experience_entry(
            statement="预热加长后通信占比上升，估图模式收益时要把通信按轮次分开算",
            evidence=["trials/%s/prof" % adjusted])]),
           True, "consistent", "总结合理：Reviewer 的微调意见被数据证实。采纳，champion 切到 t004。")

    _say(ctx, stopped, "Reviewer", "question", to="FO（vllm）", text="现在做到哪一步？在做什么方向？")
    _say(ctx, stopped, "FO（vllm）", "answer", to="Reviewer",
         text="图捕获还没动。先把通信后端换成 UCX 了，想先看通信的收益。")
    _say(ctx, stopped, "FO（vllm）", "exec_request", to="Executor",
         text="往 8001 端口发 200 条，并发 32，只看 TPOT，不记正式数据")
    _say(ctx, stopped, "Executor", "exec_result", to="FO（vllm）",
         text="TTFT 342 ms，TPOT 11.9 ms，没比基线好。原始输出在 trials/%s/run/probe.jsonl" % stopped)
    _say(ctx, stopped, "Reviewer", "decision", "判定不能继续：做的和实验卡不是一回事。", decision="stop")
    _walk(ctx, lambda n: n["kind"] == "execute" and n["ref"] == stopped, _prep_handlers(ctx))
    _track(ctx, stopped, {"decision": "stop",
                          "comments": "做的和实验卡不是一回事：卡上写的是整图捕获加长预热，实际在改通信后端。停掉，释放卡。"},
           lease_minutes=35)


def _rejected_proposal(ctx):
    """第 4 轮：一条重复提案挡在准入；另一条方案被评审拒绝。"""
    n = F.round_openers(ctx)
    assert n["kind"] == "propose", n
    F.write(ctx.root / n["output"]["path"], [F.proposal(ctx, F.candidate())])  # 和第 1 轮那条重复
    r = flow.submit(ctx, n["task_id"])
    assert r["ok"] and not r["result"]["admitted"], r
    assert any("重复" in x for x in r["result"]["rejected"][0]["reasons"]), r
    cand = _cand("通信后端换成 UCX", "comm.ucx", "comm_backend=ucx", ["comm_backend_swap_is_drop_in"], 318, 326, 314,
                 "通信占 12%，预期拿到一半")
    _submit(ctx, flow.next_task(ctx), [F.proposal(ctx, cand, direction=COMM_DIRECTION)])  # 全被挡住不算交过，同一轮接着提
    n = flow.next_task(ctx)
    assert n["kind"] == "review_card", n
    _submit(ctx, n, F.review_doc("reject", "预期区间 318 到 326 没有依据：通信只占 12%，全拿掉也只有 4 ms。先补 prof 再提"))


def main() -> int:
    _clean()
    (HERE / "heads").mkdir()
    (HERE / "skill").mkdir()
    util.set_chain_key(b"hongteng-rsi-demo")
    util.set_head_dir(HERE / "heads")
    ctx = F.new_project(HERE / "project", CONTRACT, skill_dir=HERE / "skill", tasks_root=HERE / "tasks")
    ctx.self_test = True  # 演示契约不做评测器审计
    try:
        with F.FakeService() as svc:
            F.setup(ctx, "demo-human")
            F.run_baseline(ctx, svc)
            _baseline_dialog(ctx)
            first = _adopted_experiment(ctx)
            _theory_experiment(ctx)
            _adjusted_and_stopped(ctx)
            _rejected_proposal(ctx)

        flow.request_stop(ctx, "demo-human", "演示项目：内环到此收口")
        with F.FakeService() as svc:
            r = run_final(ctx, svc)
            assert r["ok"] and r["result"]["eligible"], r

        n = flow.next_task(ctx)
        assert n["kind"] == "distill", n
        xid = exp_mod.load_entries(ctx, status="valid")[0]["experience_id"]  # 经验库是 Markdown 文件，不在注册表里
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
