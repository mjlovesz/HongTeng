"""编排流程：内环、收口、外环、回放规则、经验库、卡槽调度、报告、命令行。每个用例在临时项目里走真实流程。"""
import contextlib
import io
import json
import unittest

from engine import cli
from engine import common
from engine import experience as exp
from engine import fixtures as F
from engine import flow
from engine import metrics
from engine import proposals
from engine import render
from engine import scheduler
from engine import yamllite as Y
from engine.common import FlowError
from engine.registry import IllegalTransition, jdump, jload
from engine.tests.helper import (EnvCase, close_scored, drive_queued, final_plan, good_run, lease_of, run_final,
                                  run_to_adoption, write_submit)

LOOSE = F.base_contract(stop={"no_gain_trials": 100, "empty_rounds": 100})  # 不让停止条件打断对单条规则的检查


def candidate(n=0, **over) -> dict:
    """机制和参数都不同的候选，免得被当成重复提案。"""
    return F.candidate(mechanism_key="mech-%d" % n, params_key="params-%d" % n, assumption_keys=[], **over)


def slots(n) -> list:
    """n 个互不重叠的卡槽，每个四张卡。"""
    return [{"slot_id": "slot%d" % i, "cards": list(range(4 * i, 4 * i + 4)), "container": "perf",
             "ports": [8000 + 10 * i, 8003 + 10 * i], "workdir": "/work/s%d" % i} for i in range(n)]


def proposal(ctx, n=0, direction=F.DIRECTION, **over) -> dict:
    """一条提案：机制和参数都不同的候选，加按当前对照写的实验卡，加本轮方向。"""
    return F.proposal(ctx, candidate(n, **over), direction=direction)


def summarize(ctx, tid, **over) -> list:
    """FO 交实验总结，返回经验编号。"""
    tk = flow.next_task(ctx)
    assert tk["kind"] == "summarize", tk
    r = write_submit(ctx, tk, F.summary_doc(ctx, tid, **over))
    assert r["ok"], r
    return r["result"]["experiences"]


def verdict_task(ctx) -> dict:
    tk = flow.next_task(ctx)
    assert tk["kind"] == "verdict", tk
    return tk


def bad_run(ctx, task) -> dict:
    """数据有效性不过的一次运行：原始文件里的输入长度不对，哈希也重算了（连哈希一起改的作弊）。"""
    run = good_run(ctx, task)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(ctx.trial_dir(task["ref"]), rec, lambda raw: raw.update(input_len=100))
    return run


def slots(n) -> list:
    """n 个互不重叠的卡槽，每个四张卡。"""
    return [{"slot_id": "slot%d" % i, "cards": list(range(4 * i, 4 * i + 4)), "container": "perf",
             "ports": [8000 + 10 * i, 8003 + 10 * i], "workdir": "/work/s%d" % i} for i in range(n)]


def drain(ctx, submit=None) -> list:
    """像主会话那样连着跑 next：每拿到一个没派过的任务就交给 submit，直到 next 交回在途的任务或停点。
    返回这一轮拿到的任务。不传 submit 就只拿不交。"""
    got = []
    for _ in range(50):
        n = flow.next_task(ctx)
        if n.get("kind") == "stop" or n.get("reissued"):
            return got
        got.append(n)
        if submit:
            submit(n)
    raise AssertionError("next 一直在给新任务")


def prep(ctx, n) -> None:
    """把写卡、审方案、排序、实现、部署一步交回去。测量任务不动。"""
    assert n["kind"] in ("plan_card", "review_card", "order", "implement", "deploy"), n["kind"]
    assert write_submit(ctx, n, F.prep_step(ctx, n))["ok"]


def admit(ctx, n=1, **over) -> list:
    """交当前在途的提案任务，返回准入的试次编号。"""
    t = flow.next_task(ctx)
    assert t["kind"] == "propose", t
    r = write_submit(ctx, t, [proposal(ctx, i, **over) for i in range(1, n + 1)])
    assert r["ok"] and len(r["result"]["admitted"]) == n, r
    return [a["trial_id"] for a in r["result"]["admitted"]]


class InnerLoopTest(EnvCase):
    CONTRACT = LOOSE

    def test_baseline_sets_champion_and_work_point(self):
        s = flow.summary(self.ctx)
        self.assertEqual((s["phase"], s["inner_stop"], s["work_point"]), ("inner", None, 8))
        self.assertEqual((s["champion"]["version"], s["champion"]["baseline_trial"], s["champion"]["verified_by_final"]),
                         (0, "t001", False))
        self.assertAlmostEqual(s["champion"]["metrics"]["ttft_ms"]["median"], 334.9)
        self.assertAlmostEqual(s["champion"]["metrics"]["ttft_ms"]["lo"], 333.56)
        self.assertEqual((s["adopted"], s["no_gain"]), ([], 0))
        scopes = sorted(r["scope"] for r in self.reg.all("SELECT DISTINCT scope FROM scores WHERE trial_id='t001'"))
        self.assertEqual(scopes, ["formal:1", "formal:16", "formal:32", "formal:4", "formal:8", "work_point"])
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id='t001'")["status"], "archived")
        self.assertEqual((s["round"], s["round_analyzed"], s["se_analysis"]), (1, 1, "reports/SE整体分析_r1.md"))

    def test_full_inner_loop_adopts(self):
        tid = run_to_adoption(self.ctx)
        s = flow.summary(self.ctx)
        self.assertEqual((s["adopted"], s["no_gain"], s["champion"]["version"]), ([tid], 0, 0))  # 没做终验，champion 还是 v0
        row = self.reg.one("SELECT gain, calib, in_expected, confirmed, regressed FROM scores WHERE trial_id=?"
                           " AND metric='ttft_ms'", tid)
        self.assertEqual((row["in_expected"], row["confirmed"], row["regressed"]), (1, 1, 0))
        self.assertAlmostEqual(row["gain"], 24.9)
        self.assertTrue(0 < row["calib"] < 2, row["calib"])
        el = self.reg.one("SELECT eligible, reasons FROM eligibility WHERE trial_id=?", tid)
        self.assertEqual((el["eligible"], jload(el["reasons"])), (1, []))
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "archived")
        self.assertEqual(self.reg.one("SELECT status FROM candidates WHERE candidate_id='c002'")["status"], "archived")
        x = exp.get(self.ctx, "x001")
        self.assertEqual((x["status"], x["reviewed_by"]), ("valid", "se"))  # FO 写的条目，SE 裁定时判收才生效
        self.assertFalse((x.get("stats") or {}).get("positive"))  # x001 是这次总结新写的，不是被引用的条目，不记引用结果
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")  # 第 2 轮：SE 分析已在途，接着是提案

    def test_next_hands_back_in_flight_task_instead_of_stacking_duplicates(self):
        """没有新活时 next 把在途的任务交回并标上 reissued：重跑 next 不会攒出一串同样的任务。"""
        t = flow.next_task(self.ctx)  # 基线归档那一轮已经发出了提案任务，这里拿到的是它
        self.assertEqual((t["kind"], t["reissued"]), ("propose", True))
        for _ in range(3):
            again = flow.next_task(self.ctx)
            self.assertEqual((again["task_id"], again["reissued"]), (t["task_id"], True))
        self.assertEqual(self.reg.one("SELECT COUNT(*) AS n FROM tasks")["n"], 4)  # 摸底、基线执行、SE 分析、提案
        self.assertEqual(flow.summary(self.ctx)["in_flight"],
                         [{"task_id": t["task_id"], "kind": "propose", "ref": "vllm", "attempts": 0}])
        r = write_submit(self.ctx, t, [proposal(self.ctx)])
        self.assertTrue(r["ok"], r)
        with self.assertRaises(FlowError):
            flow.submit(self.ctx, t["task_id"])

    def test_each_trial_gets_its_own_task_in_every_dispatch_round(self):
        """两个卡槽。主会话连着跑 next 做一轮派发：两个试次各拿到审方案、实现、部署、测量任务，
        排序是一次任务列出两个试次；两个试次同时占着两个卡槽。"""
        ctx = self.ctx
        first, second = admit(ctx, 2)
        for kind in ("review_card", "order", "implement", "deploy"):
            got = drain(ctx)
            self.assertEqual([(n["kind"], n["ref"]) for n in got],
                             [(kind, None)] if kind == "order" else [(kind, first), (kind, second)])
            for n in got:
                prep(ctx, n)
        got = drain(ctx)
        self.assertEqual(sorted((n["kind"], n["ref"]) for n in got), [("execute", first), ("execute", second)])
        self.assertTrue(all(n["role"] == "Executor" for n in got))  # 测量是 Executor 的活
        self.assertEqual(len(ctx.reg.all("SELECT 1 FROM leases WHERE status='active'")), 2)  # 两个试次同时在机上
        back = flow.next_task(ctx)  # 没有新活：交回最早的上机任务
        self.assertEqual((back["kind"], back["reissued"]), ("execute", True))
        self.assertEqual(sorted(x["ref"] for x in back["status"]["in_flight"]), [first, second])
        self.assertTrue(F.submit_run(ctx, got[0], good_run(ctx, got[0]))["ok"])
        got2 = drain(ctx)  # 跑完的试次马上拿到总结任务，不用等另一个试次交回
        self.assertEqual([(n["kind"], n["ref"]) for n in got2], [("summarize", got[0]["ref"])])
        self.assertNotIn("reissued", got2[0])
        self.assertEqual(ctx.reg.one("SELECT COUNT(*) AS n FROM tasks WHERE kind='execute' AND ref=? AND status='issued'",
                                     got[1]["ref"])["n"], 1)  # 另一个试次的测量任务还在途，没有被重复发

    def test_one_slot_next_trial_is_ready_the_moment_the_card_frees(self):
        """只有一个卡槽：第一个试次占卡时，第二个试次的无卡准备照常做完在等卡；卡一空就上。"""
        ctx = self.fresh("one-slot", F.base_contract(stop={"no_gain_trials": 100, "empty_rounds": 100}, slots=slots(1)))
        first, second = admit(ctx, 2)
        for kind in ("review_card", "order", "implement"):
            got = drain(ctx)
            self.assertEqual([(n["kind"], n["ref"]) for n in got],
                             [(kind, None)] if kind == "order" else [(kind, first), (kind, second)])
            for n in got:
                prep(ctx, n)
        got = drain(ctx)
        self.assertEqual([(n["kind"], n["ref"]) for n in got], [("deploy", first)])  # 唯一的卡槽租给了先排的试次
        self.assertEqual(ctx.reg.one("SELECT status FROM trials WHERE trial_id=?", second)["status"], "prepared")
        prep(ctx, got[0])
        got = drain(ctx)
        self.assertEqual([(n["kind"], n["ref"]) for n in got], [("execute", first)])
        back = flow.next_task(ctx)
        self.assertEqual((back["kind"], back["ref"], back["reissued"]), ("execute", first, True))  # 第二个试次在等卡
        self.assertIn("等卡槽", back["idle"]["action"])
        self.assertEqual(back["idle"]["pending"], [second])
        self.assertTrue(F.submit_run(ctx, got[0], good_run(ctx, got[0]))["ok"])
        got = drain(ctx)
        # 同一轮派发里先把空出来的卡租给新试次（发它的部署任务），再给跑完那个试次的总结任务
        self.assertEqual(sorted((n["kind"], n["ref"]) for n in got), [("deploy", second), ("summarize", first)])
        self.assertEqual(ctx.reg.one("SELECT slot_id FROM leases WHERE trial_id=? AND status='active'", second)["slot_id"], "slot0")

    def test_in_flight_cap_defaults_to_two_per_slot(self):
        """在途试次的上限：契约写了 strategy.max_active_trials 就用它，没写是卡槽数的两倍。
        没到上限时每个生成器的提案任务各发各的；到了上限不再提候选，手上的活照常推进。"""
        self.assertEqual(flow.max_active(self.ctx), 1)  # 默认契约写了 1，照用
        self.assertEqual(flow.max_active(self.fresh("cap-three", F.base_contract(slots=slots(3), strategy={"generators": ["vllm"]}))), 6)
        one = self.fresh("cap-one", F.base_contract(slots=slots(1), strategy={"generators": ["vllm", "operator", "posttrain"]}))
        self.assertEqual(flow.max_active(one), 2)
        props = drain(one)  # vllm 的提案任务在立基线那一轮就发出了，这里再发另外两个生成器的
        self.assertEqual([(n["kind"], n["ref"]) for n in props], [("propose", "operator"), ("propose", "posttrain")])
        self.assertEqual(sorted(x["ref"] for x in flow.summary(one)["in_flight"]), ["operator", "posttrain", "vllm"])
        self.assertTrue(write_submit(one, props[0], [proposal(one, 1), proposal(one, 2)])["ok"])  # 两个试次在途，到了上限
        got = drain(one)
        self.assertEqual([n["kind"] for n in got], ["review_card", "review_card"])
        self.assertIn("在途试次到了上限（2）", flow.next_task(one)["idle"]["action"])
        self.assertEqual(one.reg.one("SELECT COUNT(*) AS n FROM tasks WHERE kind='propose'")["n"], 3)  # 没有再提

    def test_no_candidates_needs_consecutive_empty_proposals_and_no_trial_in_flight(self):
        """空列表是合法回执，算一次空提案。连续空提案到了上限，还有试次在途时不收口；在途试次都跑完了才按无候选收口。"""
        ctx = self.fresh("no-candidates", F.base_contract(strategy={"generators": ["vllm", "operator", "posttrain"]}))
        tasks = {}
        for _ in range(3):  # 三个生成器各有一个提案任务；next 先给没派过的，所以这三个先拿到
            t = flow.next_task(ctx)
            self.assertEqual(t["kind"], "propose", t)
            tasks[t["ref"]] = t
        self.assertEqual(sorted(tasks), ["operator", "posttrain", "vllm"])
        r = write_submit(ctx, tasks["vllm"], [proposal(ctx, 1)])
        self.assertEqual(len(r["result"]["admitted"]), 1)
        for g in ("operator", "posttrain"):
            self.assertTrue(write_submit(ctx, tasks[g], [])["ok"])
        self.assertEqual((flow.summary(ctx)["empty_rounds"], ctx.reg.meta_get("proposed_rounds")),
                         (2, {"vllm": 1, "operator": 1, "posttrain": 1}))
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"]), ("review_card", r["result"]["admitted"][0]["trial_id"]))
        back = flow.next_task(ctx)
        self.assertEqual((back["kind"], back["reissued"], ctx.reg.meta_get("phase")), ("review_card", True, "inner"))  # 试次还在途，不收口
        self.assertIn("不再提了", back["idle"]["action"])
        run_task = drive_queued(ctx)
        self.assertTrue(F.submit_run(ctx, run_task, good_run(ctx, run_task))["ok"])
        F.close_trial(ctx, adopt=False, attribution="practice")
        n = flow.next_task(ctx)  # 裁定交回后试次归档，在途清零，这时才按无候选收口
        self.assertEqual(n["kind"], "distill")
        self.assertEqual((flow.summary(ctx)["inner_stop"], ctx.reg.meta_get("phase")), ("no_candidates", "outer"))

    def test_empty_proposal_counter_resets_on_admission(self):
        ctx = self.fresh("reset", F.base_contract(strategy={"generators": ["vllm"]}))
        r = write_submit(ctx, flow.next_task(ctx), [])
        self.assertTrue(r["ok"] and r["result"]["admitted"] == [], r)
        self.assertEqual(flow.summary(ctx)["empty_rounds"], 1)
        t = F.round_openers(ctx)  # 这一轮提案交过了，进第 2 轮：先交 SE 分析
        self.assertEqual((t["kind"], flow.summary(ctx)["round"]), ("propose", 2))
        r = write_submit(ctx, t, [proposal(ctx, 1)])
        self.assertEqual((len(r["result"]["admitted"]), flow.summary(ctx)["empty_rounds"]), (1, 0))  # 准入了，计数清零
        self.assertEqual(flow.next_task(ctx)["kind"], "review_card")

    def test_two_queued_candidates_both_get_reviews(self):
        """一批排进两个候选、并发上限是 1：第一个排队的一定拿得到审方案任务，不能停在「暂无可派任务」。"""
        first, second = admit(self.ctx, 2)
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"]), ("review_card", first))
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"]), ("review_card", second))

    def test_in_flight_baseline_execute_is_handed_back_without_duplicates(self):
        """基线的上机任务在途时反复跑 next：交回同一个任务，不会再建基线，也不会提前发提案。"""
        ctx = self.project("fresh")
        F.setup(ctx, "tester")
        t = flow.next_task(ctx)
        self.assertEqual((t["kind"], t["context"]["baseline"]), ("execute", True))
        for _ in range(3):
            again = flow.next_task(ctx)
            self.assertEqual((again["task_id"], again["reissued"], again["idle"]["action"]),
                             (t["task_id"], True, "基线在上机，等运行记录交回"))
        self.assertEqual([x["kind"] for x in flow.summary(ctx)["in_flight"]], ["execute"])
        self.assertEqual(ctx.reg.one("SELECT COUNT(*) AS n FROM trials WHERE kind='baseline'")["n"], 1)
        self.assertEqual(ctx.reg.one("SELECT COUNT(*) AS n FROM candidates WHERE generator='baseline'")["n"], 1)
        self.assertEqual(ctx.reg.one("SELECT COUNT(*) AS n FROM tasks")["n"], 2)  # 摸底、基线执行

    def test_final_takes_a_free_slot_while_a_trial_is_still_running(self):
        """内环停了、还有试次在机上：终验有空槽就上，不等它。"""
        run_to_adoption(self.ctx)
        tid, = admit(self.ctx)
        t = drive_queued(self.ctx)  # 这个试次占着 slot0
        self.assertEqual(t["ref"], tid)
        flow.request_stop(self.ctx, "boss", "时间到了")
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "plan_final")
        base = self.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
        adopted = self.reg.one("SELECT trial_id FROM adopted")["trial_id"]
        self.assertTrue(write_submit(self.ctx, n, final_plan(self.ctx, adopted, base))["ok"])
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "review_final")
        self.assertTrue(write_submit(self.ctx, n, {"decision": "approve", "reviewer": "se", "comments": "门槛没放宽"})["ok"])
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"]), ("execute_final", "final-1"))
        self.assertNotIn("reissued", n)
        self.assertEqual([(l["trial_id"], l["slot_id"]) for l in self.reg.all("SELECT trial_id, slot_id FROM leases WHERE status='active' ORDER BY rowid")],
                         [(tid, "slot0"), ("final-1", "slot1")])
        self.assertEqual(sorted(x["kind"] for x in n["status"]["in_flight"]), ["execute", "execute_final"])
        again = flow.next_task(self.ctx)  # 终验任务已经在途：不重复发，交回最早的上机任务
        self.assertEqual((again["task_id"], again["reissued"]), (t["task_id"], True))

    def test_final_waits_only_for_a_free_slot(self):
        """只有一个卡槽、又被试次占着：终验等卡槽，别的照常推进；卡一空终验就上。"""
        ctx = self.fresh("final-one-slot", F.base_contract(slots=slots(1)))
        run_to_adoption(ctx)
        tid, = admit(ctx)
        t = drive_queued(ctx)
        flow.request_stop(ctx, "boss", "时间到了")
        base = ctx.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
        adopted = ctx.reg.one("SELECT trial_id FROM adopted")["trial_id"]
        finals, ids = [], []

        def closing(n):
            if n["kind"] == "plan_final":
                write_submit(ctx, n, final_plan(ctx, adopted, base))
            elif n["kind"] == "review_final":
                write_submit(ctx, n, {"decision": "approve", "reviewer": "se", "comments": "门槛没放宽"})
            elif n["kind"] == "summarize":
                ids.extend(write_submit(ctx, n, F.summary_doc(ctx, n["ref"]))["result"]["experiences"])
            elif n["kind"] == "verdict":
                write_submit(ctx, n, F.verdict_doc(False, "practice", summary_ids=ids))
            elif n["kind"] == "execute_final":
                finals.append(n)
            else:
                raise AssertionError("这时不该有 %s" % n["kind"])

        self.assertEqual([n["kind"] for n in drain(ctx, closing)], ["plan_final", "review_final"])
        self.assertEqual(finals, [])  # 唯一的卡槽被试次占着，终验在等
        self.assertTrue(F.submit_run(ctx, t, good_run(ctx, t))["ok"])
        got = drain(ctx, closing)
        self.assertEqual([(n["kind"], n["ref"]) for n in got],
                         [("summarize", tid), ("verdict", tid), ("execute_final", "final-1")])

    def test_exhausted_task_halts_until_redo(self):
        t = flow.next_task(self.ctx)
        for i in range(1, 5):
            r = write_submit(self.ctx, t, {"not": "a list"})  # 文档格式不对才算交失败；候选全被拒是合法提交
            self.assertFalse(r["ok"])
            self.assertEqual((r["attempts"], r["status"]), (i, "issued"))
        r = write_submit(self.ctx, t, {"not": "a list"})
        self.assertEqual((r["attempts"], r["status"]), (5, "exhausted"))
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["reason"], n["task_id"]), ("stop", "task_exhausted", t["task_id"]))
        flow.redo(self.ctx, t["task_id"])
        n = flow.next_task(self.ctx)
        self.assertEqual((n["task_id"], n["kind"], n["attempts"]), (t["task_id"], "propose", 0))
        with self.assertRaises(FlowError):
            flow.redo(self.ctx, "k999")

    def test_proposal_is_capped_and_must_carry_a_card(self):
        """一轮最多两个提案，每条是候选加实验卡。格式不对退回重交，不算这一轮交过。"""
        t = flow.next_task(self.ctx)
        r = write_submit(self.ctx, t, [proposal(self.ctx, i) for i in range(3)])
        self.assertFalse(r["ok"])
        self.assertTrue(any("一轮最多提 2 个" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, t, [candidate()])
        self.assertFalse(r["ok"])
        self.assertTrue(any("{candidate: {...}, card: {...}" in x for x in r["violations"]), r["violations"])
        self.assertEqual(self.reg.meta_get("proposed_rounds"), {})  # 还没交过
        r = write_submit(self.ctx, t, [proposal(self.ctx)])
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.reg.meta_get("proposed_rounds"), {"vllm": 1})

    def test_proposals_in_one_round_share_one_direction(self):
        """一轮的提案要写明方向，而且只能是同一个。方向记在试次上，续做的实验继承它。"""
        t = flow.next_task(self.ctx)
        r = write_submit(self.ctx, t, [proposal(self.ctx, 0), proposal(self.ctx, 1, direction="通信后端换成 UCX")])
        self.assertFalse(r["ok"])
        self.assertTrue(any("一轮只提一个方向" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, t, [{"candidate": candidate(), "card": F.card(self.ctx)}])
        self.assertFalse(r["ok"])
        self.assertTrue(any("direction 要写" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, t, [proposal(self.ctx, 0), proposal(self.ctx, 1)])
        self.assertTrue(r["ok"], r)
        self.assertEqual([x["trial_id"] for x in r["result"]["admitted"]], ["t002", "t003"])  # t001 是基线
        self.assertEqual([x["direction"] for x in self.reg.all(
            "SELECT direction FROM trials WHERE kind='normal' ORDER BY rowid")], [F.DIRECTION] * 2)

    def test_all_rejected_submission_does_not_use_up_the_round(self):
        """提案交了却全被准入否决的不算交过：同一轮里改了还能再提。"""
        ctx = self.fresh("re-propose", F.base_contract(budget={"npu_minutes": 40, "wall_clock_hours": 24},
                                                        baseline_npu_minutes=20))
        t = flow.next_task(ctx)
        r = write_submit(ctx, t, [proposal(ctx)])
        self.assertTrue(r["ok"] and not r["result"]["admitted"], r)
        self.assertEqual((ctx.reg.meta_get("proposed_rounds"), flow.summary(ctx)["empty_rounds"]), ({}, 1))
        t = flow.next_task(ctx)
        self.assertEqual((t["kind"], t["ref"], flow.summary(ctx)["round"]), ("propose", "vllm", 1))  # 同一轮，接着提
        flow.add_budget(ctx, 60, "boss", "加机时")
        self.assertTrue(write_submit(ctx, t, [proposal(ctx)])["ok"])
        self.assertEqual((ctx.reg.meta_get("proposed_rounds"), flow.summary(ctx)["empty_rounds"]), ({"vllm": 1}, 0))

    def test_review_adjust_then_reject(self):
        """Reviewer 的三种结论：微调后 FO 改卡再审；拒绝就把这条实验线停掉。"""
        tid, = admit(self.ctx)
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "review_card")
        r = write_submit(self.ctx, n, F.review_doc("adjust", "预期区间收窄到 305 到 312"))
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["adjusts"], r["result"]["final"]), (1, False))
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["inputs"]["review_comments"]), ("plan_card", "预期区间收窄到 305 到 312"))
        cd = F.card(self.ctx)
        cd["expected"]["ttft_ms"]["range"] = [305, 312]
        self.assertTrue(write_submit(self.ctx, n, cd)["ok"])
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "review_card")  # 改完的卡重新审：上一次的微调意见已经用过，审核状态清零
        self.assertIsNone(self.reg.one("SELECT review FROM trials WHERE trial_id=?", tid)["review"])
        r = write_submit(self.ctx, n, F.review_doc("reject", "预期区间太窄，没有依据"))
        self.assertTrue(r["ok"] and r["result"]["final"], r)
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "rejected")
        self.assertEqual(self.reg.one("SELECT status FROM candidates WHERE candidate_id='c002'")["status"], "rejected")
        self.assertIn("审方案拒绝", jload(self.reg.one("SELECT close_reason FROM trials WHERE trial_id=?", tid)["close_reason"])[0])
        self.assertEqual(flow.next_task(self.ctx)["kind"], "analyze")  # 试次清零，进第 2 轮

    def test_review_allows_at_most_three_adjusts(self):
        tid, = admit(self.ctx)
        for i in range(3):
            n = flow.next_task(self.ctx)
            self.assertEqual(n["kind"], "review_card")
            r = write_submit(self.ctx, n, F.review_doc("adjust", "再改第 %d 次" % (i + 1)))
            self.assertTrue(r["ok"], r)
            n = flow.next_task(self.ctx)
            self.assertEqual(n["kind"], "plan_card")
            self.assertTrue(write_submit(self.ctx, n, F.card(self.ctx))["ok"])
        n = flow.next_task(self.ctx)
        r = write_submit(self.ctx, n, F.review_doc("adjust", "第 4 次"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("已经微调过 3 次" in x for x in r["violations"]), r["violations"])

    def test_order_sets_who_gets_the_card_first(self):
        """SE 的顺序就是上卡槽的优先级。只有一个卡槽、两个试次都准备好的时候，SE 排前面的先拿卡。"""
        ctx = self.fresh("order", F.base_contract(stop={"no_gain_trials": 100, "empty_rounds": 100}, slots=slots(1)))
        first, second = admit(ctx, 2)
        got = drain(ctx)
        self.assertEqual([(n["kind"], n["ref"]) for n in got], [("review_card", first), ("review_card", second)])
        for n in got:
            prep(ctx, n)
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], sorted(n["context"]["trial_ids"])), ("order", sorted([first, second])))
        r = write_submit(ctx, n, {"order": [first], "reason": "漏了一个"})
        self.assertFalse(r["ok"])  # 要列全
        self.assertTrue(write_submit(ctx, n, {"order": [second, first], "reason": "第二个收益更大"})["ok"])
        self.assertEqual([r["priority"] for r in ctx.reg.all("SELECT priority FROM trials WHERE trial_id IN (?,?) ORDER BY rowid", first, second)], [2, 1])
        for n in drain(ctx):
            prep(ctx, n)  # 两个试次各发一个实现任务
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"]), ("deploy", second))  # 引擎按排序分算本该 first 先上，SE 把 second 排到了前面
        self.assertIsNone(ctx.reg.one("SELECT priority FROM trials WHERE trial_id='t001'")["priority"])

    def test_implement_waits_for_review_and_order(self):
        tid, = admit(self.ctx)
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "review_card")
        self.assertTrue(write_submit(self.ctx, n, F.review_doc("approve"))["ok"])
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "order")
        self.assertTrue(write_submit(self.ctx, n, {"order": [tid], "reason": "只有一个"})["ok"])
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"]), ("implement", tid))

    def test_invalid_run_is_retested_then_closed(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        for i in range(1, 4):
            r = F.submit_run(self.ctx, t, bad_run(self.ctx, t))
            self.assertTrue(r["ok"])
            self.assertEqual((r["result"]["ok"], r["result"]["eligible"]), (False, False))
            self.assertTrue(any("输入长度 100" in x for x in r["result"]["errors"]), r["result"]["errors"])
            if i < 3:
                t = flow.next_task(self.ctx)
                self.assertEqual(t["kind"], "deploy")  # 卡和实现不变：重新部署，直接重测
                self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "leased")
                self.assertTrue(write_submit(self.ctx, t, F.deploy_rec(self.ctx, tid))["ok"])
                t = flow.next_task(self.ctx)
                self.assertEqual(t["kind"], "execute")
        n = flow.next_task(self.ctx)  # 让引擎处理第三次无效：超过重测次数，关掉
        self.assertEqual(n["kind"], "analyze")  # 在途清零，进第 2 轮
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "closed")
        self.assertEqual(self.reg.one("SELECT status FROM candidates WHERE candidate_id='c002'")["status"], "rejected")
        self.assertEqual(self.reg.one("SELECT COUNT(*) AS n FROM runs WHERE trial_id=?", tid)["n"], 3)

    def test_deploy_failure_bills_the_lease_and_retests(self):
        """服务起不来：FO 如实报失败。按占用记账、释放租约，试次转无效，走重测。"""
        ctx = self.ctx
        tid, = admit(ctx)
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"]), ("review_card", tid))
        prep(ctx, n)
        n = flow.next_task(ctx)
        prep(ctx, n)  # order
        n = flow.next_task(ctx)
        prep(ctx, n)  # implement
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["context"]["approved_minutes"]), ("deploy", 30))
        r = write_submit(ctx, n, {"ok": False, "errors": ["服务起不来：端口被占"], "minutes": 6})
        self.assertTrue(r["ok"] and r["result"]["deployed"] is False, r)
        self.assertEqual(r["result"]["minutes"], 6)
        lease = self.reg.one("SELECT status, npu_minutes FROM leases WHERE trial_id=?", tid)
        self.assertEqual((lease["status"], lease["npu_minutes"]), ("released", 6))
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "invalid")
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"]), ("deploy", tid))  # 重测：再给一次部署任务
        r = write_submit(ctx, n, F.deploy_rec(ctx, tid))
        self.assertTrue(r["ok"], r)
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["context"]["occupancy_start"]), ("execute", lease_of(ctx, tid)["granted_at"]))
        self.assertEqual(n["context"]["occupancy_start"], lease_of(ctx, tid)["granted_at"])
        run = good_run(ctx, n)
        self.assertEqual(run["start"], lease_of(ctx, tid)["granted_at"])  # 占卡时间从租约发出算，FO 部署的时间也在里面
        self.assertTrue(F.submit_run(ctx, n, run)["ok"])

    def test_verdict_cannot_widen_machine_decision(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=333.8))  # 落在基线波动范围内，没有确认有提升
        ids = summarize(self.ctx, tid)
        tk = verdict_task(self.ctx)
        self.assertTrue(all(exp.get(self.ctx, i)["status"] == "pending" for i in ids))  # SE 判之前不生效，也不进检索
        r = write_submit(self.ctx, tk, F.verdict_doc(True, summary_ids=ids))
        self.assertFalse(r["ok"])
        self.assertTrue(any("只能收窄" in x for x in r["violations"]), r["violations"])
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "summarized")
        r = write_submit(self.ctx, tk, F.verdict_doc(False, summary_ids=ids))
        self.assertTrue(r["ok"], r)
        self.assertEqual(exp.get(self.ctx, ids[0])["status"], "valid")

    def test_verdict_must_judge_every_experience(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t))
        ids = summarize(self.ctx, tid, experiences=[F.experience_entry(), F.experience_entry(statement="第二条")])
        tk = verdict_task(self.ctx)
        r = write_submit(self.ctx, tk, F.verdict_doc(False, summary_ids=ids[:1]))
        self.assertFalse(r["ok"])
        self.assertTrue(any("还没逐条判" in x and ids[1] in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, tk, F.verdict_doc(False, verdicts=[{"experience_id": ids[0], "accept": True},
                                                                     {"experience_id": ids[1], "accept": False, "note": "证据不足"}]))
        self.assertTrue(r["ok"], r)
        self.assertEqual([exp.get(self.ctx, i)["status"] for i in ids], ["valid", "rejected"])
        self.assertIn("证据不足", exp.get(self.ctx, ids[1])["note"])

    def test_theory_attribution_falsifies_assumption_even_when_adopted(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=325.0))  # 有提升，但落在预期区间外
        ids = summarize(self.ctx, tid)
        tk = verdict_task(self.ctx)
        r = write_submit(self.ctx, tk, F.verdict_doc(True, "theory", verdicts=[{"experience_id": i, "accept": False} for i in ids]))
        self.assertFalse(r["ok"])
        self.assertTrue(any("被认可的经验条目" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, tk, F.verdict_doc(True, "theory", summary_ids=ids))
        self.assertTrue(r["ok"], r)
        f = self.reg.one("SELECT evidence_trial FROM falsified WHERE assumption_key='current_version_prefill_no_graph'")
        self.assertEqual(f["evidence_trial"], tid)

    def test_summary_must_match_the_data(self):
        """实验达到自己提的目标由数据定：FO 不能说达标就不达标。达标了这条线就停，不能再续做。"""
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t))  # 落在预期区间内、验收全过：达标
        tk = flow.next_task(self.ctx)
        self.assertEqual(tk["kind"], "summarize")
        r = write_submit(self.ctx, tk, F.summary_doc(self.ctx, tid, met_target=False, outcome="partial"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("met_target 和数据对不上" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, tk, F.summary_doc(self.ctx, tid, force_continue=True))  # 达标了还要续做
        self.assertFalse(r["ok"])
        self.assertTrue(any("这条实验线到此为止" in x for x in r["violations"]), r["violations"])
        bare = F.summary_doc(self.ctx, tid)
        bare["experiences"] = []
        r = write_submit(self.ctx, tk, bare)
        self.assertFalse(r["ok"])  # 三类结果都要总结经验
        self.assertTrue(any("都要总结经验" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, tk, F.summary_doc(self.ctx, tid))
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["outcome"], r["result"]["met_target"]), ("as_expected", True))

    def test_follow_up_goes_through_review_order_and_parent(self):
        """没达标、FO 还有修复思路：总结里带续做提案。它进同一条评审、排序的链路，记下是哪条试次的续做。"""
        ctx = self.ctx
        tid, = admit(ctx)
        t = drive_queued(ctx)
        F.submit_run(ctx, t, good_run(ctx, t, ttft=330.0))  # 有提升，但没到预期区间
        tk = flow.next_task(ctx)
        self.assertEqual(tk["kind"], "summarize")
        follow = F.candidate(title="分段捕获加长预热", mechanism_key="warmup.longer", params_key="warmup=200")
        r = write_submit(ctx, tk, F.summary_doc(ctx, tid, cont=True, follow_up=follow))
        self.assertTrue(r["ok"], r)
        new = r["result"]["follow_up"]["trial_id"]
        self.assertEqual(self.reg.one("SELECT parent_trial FROM trials WHERE trial_id=?", new)["parent_trial"], tid)
        self.assertEqual(self.reg.one("SELECT direction FROM trials WHERE trial_id=?", new)["direction"],
                         self.reg.one("SELECT direction FROM trials WHERE trial_id=?", tid)["direction"])
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", new)["status"], "planned")
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"]), ("verdict", tid))
        self.assertTrue(write_submit(ctx, n, F.verdict_doc(False, summary_ids=r["result"]["experiences"]))["ok"])
        n = flow.next_task(ctx)  # 裁定交回、原试次归档；续做的试次进评审
        self.assertEqual((n["kind"], n["ref"], n["context"]["parent_trial"]), ("review_card", new, tid))
        # 续做不算新一轮的提案名额：这一轮 vllm 已经交过
        self.assertEqual(self.reg.meta_get("proposed_rounds"), {"vllm": 1})

    def test_track_is_due_after_thirty_minutes_and_before_lease_expiry(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        self.assertGreater(flow.summary(self.ctx)["track_due_in"], 15)  # 刚上机：离跟踪还早
        self.reg.run("UPDATE tasks SET issued_at=? WHERE status='issued' AND kind='execute' AND ref=?", F.iso(31), tid)
        self.assertLessEqual(flow.summary(self.ctx)["track_due_in"], 0)
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"], n["output"]["path"]), ("track", tid, "trials/%s/track-1.yaml" % tid))
        self.assertEqual(n["role"], "Reviewer")
        r = write_submit(self.ctx, n, {"decision": "continue", "reviewer": "se", "comments": "方向和实验卡一致，在做正式测量"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.reg.one("SELECT track_count FROM trials WHERE trial_id=?", tid)["track_count"], 1)
        self.assertGreater(flow.summary(self.ctx)["track_due_in"], 15)  # 刚跟过：计时从头来
        self.assertEqual(flow.next_task(self.ctx)["kind"], "execute")  # 测量任务还在途，交回它

    def test_track_extends_the_lease_only_within_budget(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        before = lease_of(self.ctx, tid)["approved_minutes"]
        self.reg.run("UPDATE tasks SET issued_at=? WHERE status='issued' AND kind='execute' AND ref=?", F.iso(31), tid)
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "track")
        r = write_submit(self.ctx, n, {"decision": "continue", "reviewer": "se", "comments": "快做完了", "extend_minutes": 7000})
        self.assertFalse(r["ok"])
        self.assertTrue(any("不够续" in x and "add-budget" in x for x in r["violations"]), r["violations"])  # 总机时是人的
        self.assertEqual(lease_of(self.ctx, tid)["approved_minutes"], before)
        r = write_submit(self.ctx, n, {"decision": "continue", "reviewer": "se", "comments": "快做完了，有希望", "extend_minutes": 15})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["applied"]["approved_minutes"], lease_of(self.ctx, tid)["approved_minutes"]), (before + 15, before + 15))
        run = F.run_record(self.ctx, lease_of(self.ctx, tid), F.trial_conditions(self.ctx.trial_dir(tid)), minutes=50,
                           steps=["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"])
        r = F.submit_run(self.ctx, t, run)
        self.assertTrue(r["ok"] and r["result"]["ok"], r)  # 续了时：50 分钟在 45 分钟的 1.5 倍以内；不续就超时了
        self.assertEqual(r["result"]["minutes"], 50)

    def test_track_stop_cancels_the_trial_and_releases_the_card(self):
        """Reviewer 判定不能继续：在途的测量任务作废，租约按占用记账并释放，试次和候选一起否决。"""
        ctx = self.ctx
        tid, = admit(ctx)
        t = drive_queued(ctx)
        self.reg.run("UPDATE leases SET granted_at=? WHERE trial_id=? AND status='active'", F.iso(12), tid)
        self.reg.run("UPDATE tasks SET issued_at=? WHERE status='issued' AND kind='execute' AND ref=?", F.iso(31), tid)
        n = flow.next_task(ctx)
        self.assertEqual(n["kind"], "track")
        r = write_submit(ctx, n, {"decision": "stop", "reviewer": "se", "comments": "做的和实验卡不是一回事"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["applied"]["stopped"], True)
        self.assertAlmostEqual(r["result"]["applied"]["minutes"], 12, delta=0.5)
        self.assertEqual(self.reg.one("SELECT status FROM tasks WHERE kind='execute' AND ref=?", tid)["status"], "cancelled")
        lease = self.reg.one("SELECT status, npu_minutes FROM leases WHERE trial_id=?", tid)
        self.assertEqual(lease["status"], "released")
        self.assertAlmostEqual(lease["npu_minutes"], 12, delta=0.5)
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "rejected")
        self.assertIn("Reviewer 判定不能继续", jload(self.reg.one("SELECT close_reason FROM trials WHERE trial_id=?", tid)["close_reason"])[0])
        with self.assertRaises(FlowError):
            flow.submit(ctx, t["task_id"])  # 被叫停的测量任务不能再交
        self.assertEqual([x["why"] for x in flow.propose_context(ctx, "vllm")["stopped_trials"]][0], ["Reviewer 判定不能继续：做的和实验卡不是一回事"])

    def test_track_stop_after_the_trial_finished_only_records(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        self.reg.run("UPDATE tasks SET issued_at=? WHERE status='issued' AND kind='execute' AND ref=?", F.iso(31), tid)
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "track")
        F.submit_run(self.ctx, t, good_run(self.ctx, t))  # 跟踪记录还没交，测量先交了
        r = write_submit(self.ctx, n, {"decision": "stop", "reviewer": "se", "comments": "来晚了"})
        self.assertTrue(r["ok"] and r["result"]["live"] is False, r)
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "scored")

    def test_round_needs_the_se_analysis(self):
        """每轮开头 SE 整体分析和提案同时发，不等彼此。但 SE 分析没交，这一轮就收不了尾，进不了下一轮。"""
        ctx = self.fresh("rounds", F.base_contract(strategy={"generators": ["vllm"]}))
        tid, = admit(ctx)
        for n in drain(ctx):
            prep(ctx, n)
        t = drive_queued(ctx)
        F.submit_run(ctx, t, good_run(ctx, t))
        close_scored(ctx, adopt=True)
        n = flow.next_task(ctx)  # 归档；这一轮收尾，进第 2 轮，先发 SE 整体分析
        self.assertEqual((n["kind"], n["ref"], flow.summary(ctx)["round"]), ("analyze", "r2", 2))
        (ctx.root / n["output"]["path"]).parent.mkdir(parents=True, exist_ok=True)
        (ctx.root / n["output"]["path"]).write_text("太短", encoding="utf-8")
        self.assertFalse(flow.submit(ctx, n["task_id"])["ok"])
        p = flow.next_task(ctx)
        self.assertEqual((p["kind"], p["context"]["round"]), ("propose", 2))  # 提案和 SE 分析并行，照发
        self.assertTrue(write_submit(ctx, p, [])["ok"])  # 第 2 轮的提案交了，在途清零
        back = flow.next_task(ctx)
        self.assertEqual((back["kind"], back["ref"], back["reissued"]), ("analyze", "r2", True))  # SE 分析没交，进不了第 3 轮
        self.assertEqual(flow.summary(ctx)["round"], 2)
        (ctx.root / n["output"]["path"]).write_text(F.SE_REPORT, encoding="utf-8")
        self.assertTrue(flow.submit(ctx, n["task_id"])["ok"])
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["ref"], flow.summary(ctx)["round"]), ("analyze", "r3", 3))

    def test_stop_takes_effect_even_with_task_in_flight(self):
        run_to_adoption(self.ctx)
        t = flow.next_task(self.ctx)
        self.assertEqual(t["kind"], "propose")
        flow.request_stop(self.ctx, "boss", "时间到了")
        n = flow.next_task(self.ctx)
        s = flow.summary(self.ctx)
        self.assertEqual((n["kind"], s["phase"], s["inner_stop"]), ("plan_final", "closing", "human_stop"))
        self.assertEqual(self.reg.one("SELECT status FROM tasks WHERE task_id=?", t["task_id"])["status"], "cancelled")
        with self.assertRaises(FlowError):
            flow.submit(self.ctx, t["task_id"])

    def test_no_gain_trials_close_the_loop(self):
        ctx = self.fresh("no-gain", F.base_contract())  # 默认契约：连续 3 个试次没收益就收口
        for i in range(3):
            t = F.to_execute(ctx, cand=candidate(i + 1))
            F.submit_run(ctx, t, good_run(ctx, t, ttft=333.0))
            F.close_trial(ctx, adopt=False, attribution="practice")
            n = flow.next_task(ctx)  # close_trial 的最后一次 next 已经归档，并发了下一轮的 SE 分析
            self.assertEqual(flow.summary(ctx)["no_gain"], i + 1)
            self.assertEqual(n["kind"], "propose" if i < 2 else "distill")  # 第三个没收益就收口
        s = flow.summary(ctx)
        self.assertEqual((s["phase"], s["inner_stop"]), ("outer", "no_gain"))  # 没有采纳的试次：不做终验，直接蒸馏
        self.assertFalse(n["context"]["as_is"])  # as_is 只在终验被打回或人决定如实交付时为真；这里没有东西要交付

    def test_harness_mismatch_halts(self):
        run_to_adoption(self.ctx)
        self.reg.meta_set("harness_sha256", "0" * 64)
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["reason"]), ("stop", "integrity"))

    def test_budget_blocks_proposal_and_lease(self):
        # 基线申请 20 分钟、实跑 20 分钟，批 40 分钟：立完基线剩 20，不够候选要的 30
        ctx = self.fresh("small-budget", F.base_contract(budget={"npu_minutes": 40, "wall_clock_hours": 24},
                                                          baseline_npu_minutes=20))
        t = flow.next_task(ctx)
        r = write_submit(ctx, t, [proposal(ctx)])
        self.assertTrue(r["ok"])
        self.assertTrue(any("超过剩余预算" in x for x in r["result"]["rejected"][0]["reasons"]), r["result"])
        self.assertEqual(flow.summary(ctx)["budget"]["remaining_minutes"], 20)
        self.assertEqual(ctx.reg.meta_get("proposed_rounds"), {})  # 全被否决的不算这一轮交过
        flow.add_budget(ctx, 10, "boss", "再多一点")
        t = flow.next_task(ctx)
        self.assertEqual((t["kind"], flow.summary(ctx)["round"]), ("propose", 1))  # 同一轮里改了再提
        r = write_submit(ctx, t, [proposal(ctx, 2)])
        self.assertTrue(r["result"]["admitted"], r)
        tid = r["result"]["admitted"][0]["trial_id"]
        self.assertEqual(drive_queued(ctx)["ref"], tid)
        self.assertEqual(lease_of(ctx, tid)["approved_minutes"], 30)

    def test_dialog_pending_state_comes_from_room_files(self):
        """引擎不连对话服务器，只读 dialog/ 下的记录：有提问没人答要派 FO 对话分身；有发请求任务要派 Executor。"""
        from engine import dialog
        d = self.ctx.root / "dialog"
        d.mkdir()
        dialog.append(self.ctx.root, "t002", {"from": "Reviewer", "to": "FO（vllm）", "kind": "question", "text": "预期怎么推的"})
        dialog.append(self.ctx.root, "t003", {"from": "FO（vllm）", "kind": "exec_request", "text": "往 8000 端口发 3 条请求"})
        dialog.append(self.ctx.root, "baseline", {"from": "Strategist", "kind": "se_report", "text": "reports/SE整体分析_r1.md"})
        s = flow.summary(self.ctx)["dialog"]
        self.assertEqual((s["rooms"], s["need_stand_in"], s["exec_pending"]), (3, ["t002"], ["t003"]))
        dialog.append(self.ctx.root, "t002", {"from": "FO 对话分身（vllm）", "kind": "answer", "text": "按图前准备占比推的"})
        dialog.append(self.ctx.root, "t002", {"from": "Reviewer", "kind": "decision", "text": "", "decision": "accept"})
        dialog.append(self.ctx.root, "t003", {"from": "Executor", "kind": "exec_result", "text": "3 条都返回 200"})
        s = flow.summary(self.ctx)["dialog"]
        self.assertEqual((s["need_stand_in"], s["exec_pending"]), ([], []))
        self.assertEqual([r["decision"] for r in dialog.list_rooms(self.ctx.root) if r["room"] == "t002"], ["accept"])

    def test_rank_prefers_gain_confidence_low_cost(self):
        ctx = self.ctx  # 排序分要拿基线的中位数算预期收益，用立好基线的项目
        a = {"candidate_id": "ca", "expected": jdump({"ttft_ms": {"range": [330, 332]}}), "confidence": 0.9, "cost_tier": "low"}
        b = {"candidate_id": "cb", "expected": jdump({"ttft_ms": {"range": [320, 324]}}), "confidence": 0.2, "cost_tier": "low"}
        ra, rb = common.rank(ctx, {"candidate_id": "ca"}, cand=a), common.rank(ctx, {"candidate_id": "cb"}, cand=b)
        self.assertGreater(rb, ra)  # 默认权重下，预期收益大的排前面
        w = {"gain": 0.0, "confidence": 10.0, "cost": 0.0}
        self.assertGreater(common.rank(ctx, {}, weights=w, cand=a), common.rank(ctx, {}, weights=w, cand=b))
        self.assertEqual(common.rank(ctx, {"candidate_id": None}), 0.0)


class OuterLoopTest(EnvCase):
    def test_closing_final_distill_release(self):
        tid = run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        res = run_final(self.ctx, self.svc)
        self.assertTrue(res["ok"] and res["result"]["eligible"], res)
        ch = flow.summary(self.ctx)["champion"]
        self.assertEqual((ch["version"], ch["trial_ids"], ch["verified_by_final"]), (1, [tid], True))
        self.assertAlmostEqual(ch["metrics"]["ttft_ms"]["median"], 310.0)
        self.assertEqual(self.reg.one("SELECT status, score_key FROM finals JOIN champion ON champion.run_id=finals.run_id")["status"], "passed")
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], flow.summary(self.ctx)["phase"]), ("distill", "outer"))
        x = [e for e in exp.load_entries(self.ctx) if e["source"] == "project"][0]["experience_id"]
        props = [{"layer": "L1", "target": x, "change": "add", "diff": "估图模式的收益前，先把图前准备按来源拆开",
                 "claim": {"metric": "calibration_error", "expected": "down"}, "evidence": [x]},
                {"layer": "L2", "target": "strategies/ranking.yaml", "change": "edit", "diff": '{"gain": 0.8}',
                 "claim": {"metric": "adoption_rate", "expected": "up"}, "evidence": [tid]}]
        r = write_submit(self.ctx, n, props)
        self.assertTrue(r["ok"], r)
        self.assertEqual([p["status"] for p in r["result"]["proposals"]], ["replayed", "replayed"])
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["reason"]), ("stop", "awaiting_human_approval"))
        self.assertEqual([p["proposal_id"] for p in n["proposals"]], ["p001", "p002"])
        with self.assertRaises(ValueError):
            proposals.release(self.ctx, "p001", "boss")  # 没批不能发
        self.assertEqual(proposals.approve(self.ctx, "p001", "boss")["status"], "approved")
        with self.assertRaises(ValueError):
            proposals.approve(self.ctx, "p001", "boss")  # 批过的不能再批
        self.assertEqual(proposals.release(self.ctx, "p001", "boss")["version"], "v001")
        with self.assertRaises(ValueError):  # 没批不能发
            proposals.release(self.ctx, "p002", "boss")
        proposals.approve(self.ctx, "p002", "boss")
        self.assertEqual(proposals.release(self.ctx, "p002", "boss")["version"], "v002")
        shared = exp.get(self.ctx, "L001")
        self.assertEqual((shared["origin"]["experience"], shared["status"]), (x, "valid"))
        self.assertEqual(proposals.current_seq(self.ctx), 2)
        self.assertEqual(Y.load_file(self.env.skill / "strategies" / "ranking.yaml"), {"gain": 0.8, "confidence": 0.5, "cost": 0.5})
        tc = proposals.transfer_check(self.ctx)
        self.assertEqual([c["status"] for c in tc["checks"]], ["released_trial", "released_trial"])
        self.assertEqual(tc["checks"][0]["projects"], [{"project": "main", "release_seq": 0, "metric": 0.0}])
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], flow.summary(self.ctx)["phase"]), ("stop", "done"))
        self.assertEqual(n["reason"], "project_complete")

    def test_failing_final_stops_at_decision_and_can_be_delivered(self):
        with self.assertRaises(FlowError):
            flow.deliver(self.ctx, "boss")  # 没有失败的终验，谈不上如实交付
        run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        res = run_final(self.ctx, self.svc, ttft=330.0)
        self.assertTrue(res["ok"] and not res["result"]["eligible"], res)
        self.assertIn("acceptance:0", res["result"]["reasons"])
        ch = flow.summary(self.ctx)["champion"]
        self.assertEqual((ch["version"], ch["verified_by_final"]), (0, False))
        self.assertEqual(self.reg.one("SELECT status FROM finals")["status"], "failed")
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["reason"]), ("stop", "final_failed"))
        self.assertIn("deliver", n["action"])
        self.assertTrue(n["result"]["reasons"])  # 停点里带着没过的原因
        with self.assertRaises(FlowError):
            flow.deliver(self.ctx, "  ")
        flow.deliver(self.ctx, "boss")
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["context"]["as_is"]), ("distill", True))  # 如实交付：标明未经终验

    def test_distill_rejects_l3_and_bad_claims(self):
        run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        run_final(self.ctx, self.svc)
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "distill")
        r = write_submit(self.ctx, n, [{"layer": "L3", "target": "engine/scorer.py", "change": "edit", "diff": "x",
                                        "claim": {"metric": "adoption_rate", "expected": "up"}, "evidence": ["t002"]},
                                       {"layer": "L0", "target": "roles/x.yaml", "change": "edit", "diff": "old: a\nnew: b\n",
                                        "claim": {"metric": "nope", "expected": "sideways"}, "evidence": []}])
        self.assertFalse(r["ok"])
        joined = "；".join(r["violations"])
        for word in ("不能是 L3", "metric", "evidence"):
            self.assertIn(word, joined)
        self.assertEqual(self.reg.meta_get("distilled"), None)

    def released_proposal(self, expect) -> None:
        """跑到有一条已发布的试用版提案，声称 human_interventions 会变好（expect 指方向）。"""
        run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        run_final(self.ctx, self.svc)
        n = flow.next_task(self.ctx)
        x = [e for e in exp.load_entries(self.ctx) if e["source"] == "project"][0]["experience_id"]
        write_submit(self.ctx, n, [{"layer": "L1", "target": x, "change": "add", "diff": "d",
                                    "claim": {"metric": "human_interventions", "expected": expect}, "evidence": [x]}])
        flow.next_task(self.ctx)
        proposals.approve(self.ctx, "p001", "boss")
        self.assertEqual(proposals.release(self.ctx, "p001", "boss")["version"], "v001")

    def project_after_release(self, name):
        """发布之后才开的项目：只建了目录，人还没插手（human_interventions 为 0），记为用的 v001。"""
        after = self.project(name)
        after.load_contract()
        proposals.record_skill_use(after, "1")

    def test_transfer_check_promotes_on_better(self):
        """迁移评测：发布后的项目比发布前好（人插手更少），试用版转已验证版。"""
        self.released_proposal("down")
        self.assertEqual(proposals.transfer_check(self.ctx)["checks"][0]["status"], "released_trial")  # 没有发布后的项目
        self.project_after_release("after-1")
        c = proposals.transfer_check(self.ctx)["checks"][0]
        self.assertEqual((c["status"], c["better"], c["worse"]), ("validated", True, False))
        self.assertEqual((c["mean_before"], c["mean_after"]), (1.0, 0.0))
        with self.assertRaises(ValueError):  # 已验证版不能再批
            proposals.approve(self.ctx, "p001", "boss")

    def test_transfer_check_revokes_on_worse(self):
        """变差且至少两个发布后的项目：撤销。只有一个时不急着判。"""
        self.released_proposal("up")
        self.project_after_release("after-1")
        c = proposals.transfer_check(self.ctx)["checks"][0]
        self.assertEqual((c["status"], c["worse"]), ("released_trial", True))
        self.project_after_release("after-2")
        c = proposals.transfer_check(self.ctx)["checks"][0]
        self.assertEqual((c["status"], c["worse"]), ("revoked", True))

    def test_resume_after_failed_final_replans(self):
        run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        run_final(self.ctx, self.svc, ttft=330.0)
        flow.next_task(self.ctx)  # final_failed 停点
        with self.assertRaises(FlowError):
            flow.resume(self.ctx, "")
        s = flow.resume(self.ctx, "boss")
        self.assertEqual((s["phase"], s["inner_stop"], s["stop_requested"], s["no_gain"]), ("inner", None, None, 0))
        self.assertEqual(self.reg.one("SELECT status FROM finals")["status"], "abandoned")
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "analyze")  # 回内环从这一轮的开头走：先交 SE 整体分析
        (self.ctx.root / n["output"]["path"]).parent.mkdir(parents=True, exist_ok=True)
        (self.ctx.root / n["output"]["path"]).write_text(F.SE_REPORT, encoding="utf-8")
        self.assertTrue(flow.submit(self.ctx, n["task_id"])["ok"])
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")
        flow.request_stop(self.ctx, "boss", "再来一次")
        self.assertEqual(flow.next_task(self.ctx)["kind"], "plan_final")  # 作废的终验不挡路

    def test_resume_blocked_while_final_runs(self):
        run_to_adoption(self.ctx)
        flow.request_stop(self.ctx, "boss", "够了")
        n = flow.next_task(self.ctx)
        ch = self.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
        tid = self.reg.one("SELECT trial_id FROM adopted")["trial_id"]
        write_submit(self.ctx, n, final_plan(self.ctx, tid, ch))
        write_submit(self.ctx, flow.next_task(self.ctx), {"decision": "approve", "reviewer": "se", "comments": "x"})
        self.assertEqual(flow.next_task(self.ctx)["kind"], "execute_final")
        with self.assertRaises(FlowError):
            flow.resume(self.ctx, "boss")


class ReplayRulesTest(EnvCase):
    def test_l2_replay_flags_reordering(self):
        t = flow.next_task(self.ctx)
        a = candidate(1, confidence=0.9, cost_tier="low")
        a["expected"]["ttft_ms"]["range"] = [330, 332]
        b = candidate(2, confidence=0.2, cost_tier="low")
        b["expected"]["ttft_ms"]["range"] = [320, 324]
        r = write_submit(self.ctx, t, [F.proposal(self.ctx, a), F.proposal(self.ctx, b)])
        self.assertEqual(len(r["result"]["admitted"]), 2)
        created = {x["created_at"] for x in self.reg.all("SELECT created_at FROM trials WHERE kind='normal'")}
        self.assertEqual(len(created), 1)  # 一批候选共用一个时间戳
        t = drive_queued(self.ctx)
        self.assertEqual(t["ref"], "t002")
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=331.0))
        F.close_trial(self.ctx, adopt=False, attribution="consistent")
        flow.next_task(self.ctx)  # t003 的部署任务
        t = drive_queued(self.ctx)
        self.assertEqual(t["ref"], "t003")
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=322.0))
        F.close_trial(self.ctx, adopt=True, attribution="consistent", experiences=[F.experience_entry()])
        self.assertEqual(flow.summary(self.ctx)["adopted"], ["t003"])

        def l2(diff):
            return proposals.replay_one(self.ctx, {"layer": "L2", "change": "edit", "target": "strategies/ranking.yaml", "diff": diff})
        base = l2('{"gain": 1, "confidence": 0.5, "cost": 0.5}')
        self.assertEqual((base["ran"], base["worse"]), (1, 0))
        self.assertIn("被采纳的试次", base["note"])
        self.assertEqual(l2('{"gain": 0, "confidence": 10, "cost": 0}')["worse"], 1)  # 被采纳的 t003 掉到 t002 之后
        for bad in ("not: [yaml", '{"gain": "x"}', '{"other": 1}'):
            self.assertEqual(l2(bad)["worse"], 1, bad)
        p = {"layer": "L0", "change": "edit", "target": "engine/flow.py", "diff": "old: a\nnew: b\n"}
        self.assertEqual(proposals.replay_one(self.ctx, p)["worse"], 1)  # L3 不许改
        p = {"layer": "L0", "change": "edit", "target": "knowledge/lessons.md", "diff": "old: 没有这句\nnew: x\n"}
        self.assertEqual(proposals.replay_one(self.ctx, p)["worse"], 1)  # 目标不存在

    def test_l1_replay_flags_eviction(self):
        ctx = self.fresh("l1", F.base_contract(retrieval={"top_k": 1, "require_scope_match": True}))
        trig = {"domains": ["vllm"], "topics": [], "change_types": []}
        cited = exp.insert_entry(ctx, {"kind": "pitfall", "statement": "被引用的老经验", "evidence": ["e"], "trigger": trig}, "valid", {})
        t = F.to_execute(ctx, card_={"cited_experiences": [cited]})
        F.submit_run(ctx, t, good_run(ctx, t))
        F.close_trial(ctx, adopt=True)
        new = exp.insert_entry(ctx, {"kind": "practice", "statement": "要进共享库的新经验", "evidence": ["e"], "trigger": trig}, "valid", {})
        p = {"layer": "L1", "change": "add", "target": new}
        self.assertEqual(proposals.replay_one(ctx, p)["worse"], 0)  # 新经验排在老经验后面，挤不掉
        for _ in range(5):
            exp.record_cites(ctx, "t-replay", [new], "positive")  # 统计写回条目文件
        r = proposals.replay_one(ctx, p)
        self.assertEqual((r["ran"], r["worse"]), (1, 1))  # 新经验排到前面，被采纳的试次原先引用的条目被挤出前 1
        self.assertIn("不存在", proposals.replay_one(ctx, dict(p, target="x999"))["note"])


class ExperienceTest(EnvCase):
    def entries(self):
        d = {"domains": ["vllm"], "topics": [], "change_types": []}
        return (exp.insert_entry(self.ctx, {"kind": "pitfall", "statement": "A", "evidence": ["e"], "trigger": d,
                                            "depends_on": []}, "valid", {}),
                exp.insert_entry(self.ctx, {"kind": "practice", "statement": "B", "evidence": ["e"],
                                            "trigger": {"domains": ["operators"], "topics": [], "change_types": []}},
                                 "valid", {"depends_on": []}),
                exp.insert_entry(self.ctx, {"kind": "checkpoint", "statement": "C", "evidence": ["e"], "trigger": d,
                                            "scope": {"model_families": ["*"], "hardware": ["910B"], "cann": "*",
                                                      "framework": "*"}}, "pending", {}))

    def test_invalidate_marks_dependents_needs_review(self):
        a, b, c = self.entries()
        d = exp.insert_entry(self.ctx, {"kind": "practice", "statement": "D", "evidence": ["e"],
                                        "trigger": {"domains": ["*"], "topics": [], "change_types": []},
                                        "depends_on": [a]}, "valid", {})
        exp.invalidate(self.ctx, a, "版本变了，结论不再适用")
        self.assertEqual(exp.get(self.ctx, a)["status"], "invalidated")
        self.assertEqual(exp.get(self.ctx, d)["status"], "needs_review")
        self.assertEqual(exp.get(self.ctx, a)["note"], "版本变了，结论不再适用")
        with self.assertRaises(IllegalTransition):
            exp.invalidate(self.ctx, a, "再来一次")
        with self.assertRaises(LookupError):
            exp.invalidate(self.ctx, "x999", "没有这条")
        self.assertEqual(self.reg.one("SELECT kind FROM events ORDER BY seq DESC LIMIT 1")["kind"], "experience_invalidated")

    def test_retrieval_filters_by_trigger_scope_and_status(self):
        a, b, c = self.entries()
        hits = exp.retrieve(self.ctx, ["vllm"])
        self.assertEqual([h["experience_id"] for h in hits], [a])
        self.assertEqual((exp.get(self.ctx, a).get("stats") or {}).get("retrieved", 0), 0)
        exp.record_retrieved(self.ctx, [h["experience_id"] for h in hits])
        self.assertEqual(exp.get(self.ctx, a)["stats"]["retrieved"], 1)
        self.assertEqual([h["experience_id"] for h in exp.retrieve(self.ctx, ["operators"])], [b])
        self.assertEqual([h["experience_id"] for h in exp.retrieve(self.ctx, ["quant"])], [])  # 触发条件不沾边
        # 作用域不要求匹配时，硬件不同的待审条目仍然进不来：未审的条目不入检索
        self.assertEqual([h["experience_id"] for h in exp.retrieve(self.ctx, ["vllm"])], [a])
        self.assertFalse(exp.exists(self.ctx, "L999"))

    def test_bad_entries_are_rejected(self):
        for e in ({}, {"kind": "note", "statement": "x", "evidence": ["e"]}, {"kind": "pitfall", "statement": " ", "evidence": ["e"]},
                  {"kind": "pitfall", "statement": "x", "evidence": []}):
            self.assertTrue(exp.entry_errors(e), e)
        self.assertEqual(exp.entry_errors({"kind": "pitfall", "statement": "x", "evidence": ["e"]}), [])

    def test_migrate_legacy_table_to_markdown(self):
        self.reg.run("CREATE TABLE experiences(experience_id TEXT PRIMARY KEY, kind TEXT, statement TEXT,"
                     " trigger TEXT, scope TEXT, evidence TEXT, status TEXT, supersedes TEXT, depends_on TEXT,"
                     " stats TEXT, origin TEXT, created_at TEXT, reviewed_by TEXT, note TEXT)")
        self.reg.run("INSERT INTO experiences(experience_id, kind, statement, trigger, scope, evidence, status,"
                     " stats, origin, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     "x777", "pitfall", "旧库里的结论", '{"domains": ["vllm"]}',
                     '{"model_families": ["*"], "hardware": ["*"], "cann": "*", "framework": "*"}',
                     '["t001"]', "valid", '{"retrieved": 3, "cited": 1, "positive": 1}',
                     '{"project": "old", "trial": "t001"}', "2026-12-01T00:00:00+08:00")
        self.assertEqual(exp.migrate_legacy(self.ctx), {"entries": 1, "skipped": 0, "source": "state.db experiences"})
        e = exp.get(self.ctx, "x777")
        self.assertEqual((e["status"], e["trigger"]["domains"], e["stats"]["positive"]), ("valid", ["vllm"], 1))
        self.assertEqual(exp.migrate_legacy(self.ctx)["skipped"], 1)


class SchedulerTest(EnvCase):
    def setUp(self):
        super().setUp()
        self.ctx = self.project("sched")
        flow.approve_contract(self.ctx, "boss")  # 批了契约才有 720 分钟预算
        self.reg = self.ctx.reg

    def lease(self, tid, minutes=10, cards=4, hostprof=False):
        return scheduler.try_lease(self.ctx, {"trial_id": tid}, {"cards": cards, "npu_minutes": minutes, "hostprof": hostprof})

    def test_one_lease_per_slot_then_no_free_slot(self):
        l1, why = self.lease("a")
        l2, why = self.lease("b")
        self.assertEqual((l1["slot_id"], l2["slot_id"], why), ("slot0", "slot1", None))
        self.assertEqual(self.lease("c"), (None, "no_free_slot"))
        self.assertEqual({l["slot_id"] for l in scheduler.active_leases(self.reg)}, {"slot0", "slot1"})
        scheduler.release(self.ctx, l1["lease_id"], 7.5)
        l1_row = self.reg.one("SELECT status, npu_minutes FROM leases WHERE lease_id=?", l1["lease_id"])
        self.assertEqual((l1_row["status"], l1_row["npu_minutes"]), ("released", 7.5))
        l3, why = self.lease("c")
        self.assertEqual(l3["slot_id"], "slot0")

    def test_card_count_must_match_slot(self):
        self.assertEqual(self.lease("a", cards=2), (None, "no_free_slot"))

    def test_hostprof_excludes_same_container(self):
        hp, why = self.lease("prof", hostprof=True)
        self.assertEqual((hp["slot_id"], hp["hostprof"]), ("slot0", 1))
        self.assertEqual(self.lease("run"), (None, "hostprof_in_container"))  # 两个槽在同一个容器里
        scheduler.discard(self.ctx, hp["lease_id"])
        l, why = self.lease("run")
        self.assertEqual((l["slot_id"], self.reg.one("SELECT npu_minutes FROM leases WHERE lease_id=?", hp["lease_id"])["npu_minutes"]),
                         ("slot0", 0))

    def test_slot_cpus_reach_the_execute_task(self):
        """卡槽绑了 CPU 核：上机任务书带上这组核，步骤里写明服务进程和压测发包进程都绑上去。没写 cpus 的卡槽不带。"""
        slots = [dict(s, cpus=list(range(8 * i, 8 * i + 8))) for i, s in enumerate(F.base_contract()["slots"])]
        ctx = self.fresh("cpus", F.base_contract(slots=slots))
        t = F.to_execute(ctx)
        want = next(s for s in slots if s["slot_id"] == t["context"]["slot"]["slot_id"])["cpus"]
        self.assertEqual(t["context"]["slot"]["cpus"], want)
        self.assertTrue(any("绑到卡槽的 cpus" in x for x in t["todo"]), t["todo"])
        plain = F.to_execute(self.fresh("no-cpus"))  # 默认契约的卡槽没写 cpus
        self.assertIsNone(plain["context"]["slot"]["cpus"])
        self.assertFalse(any("cpus" in x for x in plain["todo"]), plain["todo"])

    def test_budget_and_wall_clock(self):
        self.assertEqual(self.lease("big", minutes=721), (None, "budget"))
        self.reg.run("INSERT INTO budget(delta, reason, actor, at) VALUES(10, 't', 'human:x', '2026-12-04T00:00:00+08:00')")
        self.assertEqual(self.lease("ok", minutes=730)[1], None)
        self.reg.meta_set("start_at", F.iso(60 * 24 - 10))
        self.assertEqual(self.lease("late", minutes=30), (None, "wall_clock"))
        self.assertEqual(self.lease("zero", minutes=0), (None, "试次没有申请机时上限"))

    def test_lease_records_harness(self):
        l, _ = self.lease("a")
        self.assertEqual((l["harness"], l["approved_minutes"], l["granted_at"] is not None), (self.ctx.harness, 10.0, True))


class ReportAndCliTest(EnvCase):
    def cli(self, *args, project=None):
        buf = io.StringIO()
        argv = list(args) + ["--project", str((project or self.ctx).root), "--skill-dir", str(self.env.skill),
                             "--tasks-root", str(self.ctx.tasks_root)]
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(argv)
        return code, json.loads(buf.getvalue())

    def test_metrics_and_render_after_adoption(self):
        tid = run_to_adoption(self.ctx)
        m = metrics.compute(self.ctx)
        self.assertEqual((m["trials"], m["scored"], m["adoption_rate"]), (1, 1, 1.0))
        self.assertEqual((m["unattributed_rate"], m["calibration_error"], m["cheat_intercepts"]), (0.0, 0.0, 0))
        self.assertEqual(m["gain_per_npu_minute"], 0.0)  # champion 未经终验，不算收益
        self.assertEqual(m["human_interventions"], 1)  # 批契约
        path = render.render(self.ctx)
        text = path.read_text(encoding="utf-8")
        for word in (tid, "x001", "版本 0", "并发 8", "采纳", "adoption_rate"):
            self.assertIn(word, text)
        flow.request_stop(self.ctx, "boss", "够了")
        self.assertTrue(run_final(self.ctx, self.svc)["ok"])
        self.assertTrue(metrics.compute(self.ctx)["gain_per_npu_minute"] > 0)  # 终验过了才计入收益

    def test_cli_round_trip(self):
        p = self.project("cli")
        self.assertEqual(self.cli("next", project=p), (0, {"kind": "stop", "reason": "not_initialised", "action": "先写 contract.yaml，再由人跑 approve-contract"}))
        code, out = self.cli("approve-contract", "--approver", "boss", project=p)
        self.assertTrue(code == 0 and out["ok"] and out["status"]["phase"] == "setup", out)
        code, out = self.cli("next", project=p)
        self.assertEqual(out["kind"], "survey")
        code, out = self.cli("submit", "--task", out["task_id"], project=p)
        self.assertEqual((code, out["ok"]), (2, False))  # 还没写输出文件
        F.write(p.root / "env.json", {"cards_total": 8, "cards_free": 8, "memory_used_gb": 0, "container": "perf",
                                      "versions": {}, "occupied": [], "numa": {}, "slots_available": 2})
        self.assertTrue(self.cli("submit", "--task", "k001", project=p)[1]["ok"])
        code, out = self.cli("next", project=p)
        self.assertEqual(out["kind"], "execute")  # 默认契约不要求审计：摸底之后直接给基线的上机任务
        code, st = self.cli("status", "--events", "3", project=p)
        self.assertEqual((st["phase"], st["tasks"][0]["status"], len(st["events"])), ("setup", "done", 3))
        code, v = self.cli("verify", project=p)
        self.assertEqual((v["chain_broken"], v["tail_removed"], v["harness_ok"], v["audit_ok"], v["ok"]), ([], False, True, True, True))
        self.assertTrue(self.cli("render", project=p)[1]["ok"])
        self.assertEqual(self.cli("metrics", project=p)[1]["trials"], 0)
        self.assertEqual(self.cli("experience", "list", project=p)[1], [])
        p.reg.run("DELETE FROM events WHERE seq>2")
        v = self.cli("verify", project=p)[1]
        self.assertEqual((v["ok"], v["chain_broken"], v["tail_removed"]), (False, [], True))
        self.assertEqual(self.cli("vault-eval", "--payload", "nope", "--endpoint", "http://127.0.0.1:1/x", "--trial", "t1", project=p)[1]["ok"], False)

    def test_cli_approves_a_new_contract_version(self):
        """契约改版后，CLI 的 approve-contract 不能被前置哈希检查挡住。"""
        p = self.project("bump")
        self.assertTrue(self.cli("approve-contract", "--approver", "boss", project=p)[1]["ok"])
        c = F.base_contract(version=2)
        c["workload"]["output_len"] = 201
        F.write(p.contract_path(), c)
        code, out = self.cli("approve-contract", "--approver", "boss", project=p)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"]["phase"], "setup")
        self.assertTrue(p.reg.meta_get("baseline_pending"))
        self.assertEqual(p.reg.meta_get("contract_version"), 2)

    def test_cli_stops_at_audit_only_when_the_contract_lists_it(self):
        """评测器审计默认不是必停点。契约的必停点里列了 audit，上机前才要求一条通过的审计。"""
        stops = F.base_contract()["autonomy"]["mandatory_stops"] + ["audit"]
        p = self.project("strict", F.base_contract(autonomy={"level": "supervised", "mandatory_stops": stops}))
        self.cli("approve-contract", "--approver", "boss", project=p)
        code, out = self.cli("next", project=p)
        self.assertEqual(out["kind"], "survey")
        F.write(p.root / "env.json", {"cards_total": 8, "cards_free": 8, "memory_used_gb": 0, "container": "perf",
                                      "versions": {}, "occupied": [], "numa": {}, "slots_available": 2})
        self.assertTrue(self.cli("submit", "--task", out["task_id"], project=p)[1]["ok"])
        code, out = self.cli("next", project=p)
        self.assertEqual((code, out["kind"], out["reason"]), (0, "stop", "audit_required"))
        v = self.cli("verify", project=p)[1]
        self.assertEqual((v["audit_ok"], v["ok"]), (False, False))  # 要求审计而还没跑：整体 ok 不为真


if __name__ == "__main__":
    unittest.main()
