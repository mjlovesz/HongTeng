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
from engine.tests.helper import EnvCase, drive_queued, final_plan, good_run, lease_of, run_final, run_to_adoption, write_submit

LOOSE = F.base_contract(stop={"no_gain_trials": 100, "empty_rounds": 100})  # 不让停止条件打断对单条规则的检查


def candidate(n=0, **over) -> dict:
    """机制和参数都不同的候选，免得被当成重复提案。"""
    return F.candidate(mechanism_key="mech-%d" % n, params_key="params-%d" % n, assumption_keys=[], **over)


def verdict(adopt, attribution="consistent", experiences=None) -> dict:
    return F.verdict_doc(adopt, attribution, experiences)


def bad_run(ctx, task) -> dict:
    """数据有效性不过的一次运行：原始文件里的输入长度不对，哈希也重算了（连哈希一起改的作弊）。"""
    run = good_run(ctx, task)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(ctx.trial_dir(task["ref"]), rec, lambda raw: raw.update(input_len=100))
    return run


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
        x = self.reg.one("SELECT status, stats FROM experiences WHERE experience_id='x001'")
        self.assertEqual(x["status"], "valid")
        self.assertFalse(jload(x["stats"]).get("positive"))  # x001 是这次裁定新写的，不是被引用的条目，不记引用结果
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")

    def test_next_does_not_stack_duplicate_tasks(self):
        t = flow.next_task(self.ctx)
        self.assertEqual(t["kind"], "propose")
        self.assertEqual({flow.next_task(self.ctx)["task_id"] for _ in range(3)}, {t["task_id"]})
        self.assertEqual(self.reg.one("SELECT COUNT(*) AS n FROM tasks")["n"], 3)  # 摸底、基线执行、提案
        r = write_submit(self.ctx, t, [candidate()])
        self.assertTrue(r["ok"], r)
        with self.assertRaises(FlowError):
            flow.submit(self.ctx, t["task_id"])
        tid = r["result"]["admitted"][0]["trial_id"]
        t = drive_queued(self.ctx)
        self.assertEqual((t["kind"], t["ref"]), ("execute", tid))
        self.assertEqual({flow.next_task(self.ctx)["task_id"] for _ in range(3)}, {t["task_id"]})

    def test_two_queued_candidates_both_get_cards(self):
        """一批排进两个候选、并发上限是 1：第一个排队的一定拿得到写卡任务，不能停在「暂无可派任务」。"""
        t = flow.next_task(self.ctx)
        r = write_submit(self.ctx, t, [candidate(1), candidate(2)])
        self.assertEqual(len(r["result"]["admitted"]), 2)
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["ref"]), ("plan_card", "t002"))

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

    def test_review_reject_three_times_voids_candidate(self):
        t = flow.next_task(self.ctx)
        r = write_submit(self.ctx, t, [candidate()])
        tid = r["result"]["admitted"][0]["trial_id"]
        for i in range(1, 4):
            n = flow.next_task(self.ctx)  # plan_card：第一次，或按审卡意见重写
            self.assertEqual(n["kind"], "plan_card")
            self.assertTrue(write_submit(self.ctx, n, F.card(compare_to="t001"))["ok"])
            n = flow.next_task(self.ctx)
            self.assertEqual(n["kind"], "review_card")
            r = write_submit(self.ctx, n, {"decision": "reject", "reviewer": "se", "comments": "预期区间太宽"})
            self.assertTrue(r["ok"], r)
            self.assertEqual((r["result"]["final"], r["result"]["revisions"]), (i == 3, i))
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "rejected")
        self.assertEqual(self.reg.one("SELECT status FROM candidates WHERE candidate_id='c002'")["status"], "rejected")
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")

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
                self.assertEqual(t["kind"], "execute")
                self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "leased")
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")  # 让引擎处理第三次无效：超过重测次数，关掉
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "closed")
        self.assertEqual(self.reg.one("SELECT status FROM candidates WHERE candidate_id='c002'")["status"], "rejected")
        self.assertEqual(self.reg.one("SELECT COUNT(*) AS n FROM runs WHERE trial_id=?", tid)["n"], 3)

    def test_verdict_cannot_widen_machine_decision(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=333.8))  # 落在基线波动范围内，没有确认有提升
        tk = flow.next_task(self.ctx)
        self.assertEqual(tk["kind"], "verdict")
        r = write_submit(self.ctx, tk, verdict(True))
        self.assertFalse(r["ok"])
        self.assertTrue(any("只能收窄" in x for x in r["violations"]), r["violations"])
        self.assertEqual(self.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "scored")
        r = write_submit(self.ctx, tk, verdict(False))
        self.assertTrue(r["ok"], r)

    def test_theory_attribution_falsifies_assumption_even_when_adopted(self):
        t = F.to_execute(self.ctx)
        tid = t["ref"]
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=325.0))  # 有提升，但落在预期区间外
        tk = flow.next_task(self.ctx)
        r = write_submit(self.ctx, tk, verdict(True, "theory"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("先写经验条目" in x for x in r["violations"]), r["violations"])
        r = write_submit(self.ctx, tk, verdict(True, "theory", [F.experience_entry()]))
        self.assertTrue(r["ok"], r)
        f = self.reg.one("SELECT evidence_trial FROM falsified WHERE assumption_key='current_version_prefill_no_graph'")
        self.assertEqual(f["evidence_trial"], tid)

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
            tk = flow.next_task(ctx)
            self.assertEqual(tk["kind"], "verdict")
            r = write_submit(ctx, tk, verdict(False, "practice"))
            self.assertTrue(r["ok"], r)
            n = flow.next_task(ctx)  # 这一步归档试次：没收益计数加一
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
        r = write_submit(ctx, t, [candidate()])
        self.assertTrue(r["ok"])
        self.assertTrue(any("超过剩余预算" in x for x in r["result"]["rejected"][0]["reasons"]), r["result"])
        self.assertEqual(flow.summary(ctx)["budget"]["remaining_minutes"], 20)
        flow.add_budget(ctx, 10, "boss", "再多一点")
        t = flow.next_task(ctx)
        r = write_submit(ctx, t, [candidate(2)])
        self.assertTrue(r["result"]["admitted"], r)
        tid = r["result"]["admitted"][0]["trial_id"]
        self.assertEqual(drive_queued(ctx)["ref"], tid)
        self.assertEqual(lease_of(ctx, tid)["approved_minutes"], 30)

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
        x = self.reg.one("SELECT experience_id FROM experiences")["experience_id"]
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
        lib = self.ctx.library()
        try:
            shared = lib.one("SELECT statement, origin, status FROM experiences WHERE experience_id='L001'")
            self.assertEqual((json.loads(shared["origin"])["experience"], shared["status"]), (x, "valid"))
            self.assertEqual(lib.meta_get("release_seq"), 2)
        finally:
            lib.close()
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
        x = self.reg.one("SELECT experience_id FROM experiences")["experience_id"]
        write_submit(self.ctx, n, [{"layer": "L1", "target": x, "change": "add", "diff": "d",
                                    "claim": {"metric": "human_interventions", "expected": expect}, "evidence": [x]}])
        flow.next_task(self.ctx)
        proposals.approve(self.ctx, "p001", "boss")
        self.assertEqual(proposals.release(self.ctx, "p001", "boss")["version"], "v001")

    def project_after_release(self, name):
        """发布之后才开的项目：只建了目录，人还没插手（human_interventions 为 0），记为用的 v001。"""
        after = self.project(name)
        after.load_contract()
        lib = self.ctx.library()
        try:
            lib.run("INSERT INTO skill_use(project, release_version, at) VALUES(?,?,?)", str(after.root), "1", F.iso(0))
        finally:
            lib.close()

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
        r = write_submit(self.ctx, t, [a, b])
        self.assertEqual(len(r["result"]["admitted"]), 2)
        created = {x["created_at"] for x in self.reg.all("SELECT created_at FROM trials WHERE kind='normal'")}
        self.assertEqual(len(created), 1)  # 一批候选共用一个时间戳
        t = drive_queued(self.ctx)
        self.assertEqual(t["ref"], "t002")
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=331.0))
        write_submit(self.ctx, flow.next_task(self.ctx), verdict(False, "consistent"))
        flow.next_task(self.ctx)
        t = drive_queued(self.ctx)
        self.assertEqual(t["ref"], "t003")
        F.submit_run(self.ctx, t, good_run(self.ctx, t, ttft=322.0))
        write_submit(self.ctx, flow.next_task(self.ctx), verdict(True, "consistent", [F.experience_entry()]))
        flow.next_task(self.ctx)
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
        ctx.reg.run("UPDATE experiences SET stats='{\"cited\": 5, \"positive\": 5}' WHERE experience_id=?", new)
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
        self.assertEqual(self.reg.one("SELECT status FROM experiences WHERE experience_id=?", a)["status"], "invalidated")
        self.assertEqual(self.reg.one("SELECT status FROM experiences WHERE experience_id=?", d)["status"], "needs_review")
        self.assertEqual(self.reg.one("SELECT note FROM experiences WHERE experience_id=?", a)["note"], "版本变了，结论不再适用")
        with self.assertRaises(IllegalTransition):
            exp.invalidate(self.ctx, a, "再来一次")
        with self.assertRaises(LookupError):
            exp.invalidate(self.ctx, "x999", "没有这条")
        self.assertEqual(self.reg.one("SELECT kind FROM events ORDER BY seq DESC LIMIT 1")["kind"], "experience_invalidated")

    def test_retrieval_filters_by_trigger_scope_and_status(self):
        a, b, c = self.entries()
        hits = exp.retrieve(self.ctx, ["vllm"])
        self.assertEqual([h["experience_id"] for h in hits], [a])
        self.assertEqual(jload(self.reg.one("SELECT stats FROM experiences WHERE experience_id=?", a)["stats"]).get("retrieved", 0), 0)
        exp.record_retrieved(self.ctx, [h["experience_id"] for h in hits])
        self.assertEqual(jload(self.reg.one("SELECT stats FROM experiences WHERE experience_id=?", a)["stats"])["retrieved"], 1)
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
        self.assertEqual((code, out["kind"], out["reason"]), (0, "stop", "audit_required"))  # 摸底之后、审计之前：不放行
        code, st = self.cli("status", "--events", "3", project=p)
        self.assertEqual((st["phase"], st["tasks"][0]["status"], len(st["events"])), ("setup", "done", 3))
        code, v = self.cli("verify", project=p)
        # 链和指纹都没问题；这个项目还没跑 audit，所以整体 ok 不为真
        self.assertEqual((v["chain_broken"], v["tail_removed"], v["harness_ok"], v["audit_ok"], v["ok"]), ([], False, True, False, False))
        self.assertTrue(self.cli("render", project=p)[1]["ok"])
        self.assertEqual(self.cli("metrics", project=p)[1]["trials"], 0)
        self.assertEqual(self.cli("experience", "list", project=p)[1], [])
        p.reg.run("DELETE FROM events WHERE seq>2")
        v = self.cli("verify", project=p)[1]
        self.assertEqual((v["ok"], v["chain_broken"], v["tail_removed"]), (False, [], True))
        self.assertEqual(self.cli("vault-eval", "--payload", "nope", "--endpoint", "http://127.0.0.1:1/x", "--trial", "t1", project=p)[1]["ok"], False)


if __name__ == "__main__":
    unittest.main()
