"""SLA 的判定位置：基线没达标不是无效，日常实验不按 SLA 一票否决，终验才卡 SLA。"""
import unittest

from engine import fixtures as F
from engine import flow
from engine.tests.helper import EnvCase, lease_of, write_submit


def slab_contract():
    """所有并发点都不满足 SLA 的契约：c1 也有 146 ms / 9.63 ms，超过 100 / 5。"""
    c = F.base_contract()
    c["goal"]["sla"] = {"ttft_ms": 100, "tpot_ms": 5}
    return c


def conditions_at(trial_dir, work_point, ttft, tpot, qps):
    """工作点放在 work_point，另测并发 1；工作点的三条指标都能单独设。"""
    conds = []
    for cond, kind, n in ((work_point, "work_point", 6), (1, "c1", 6)):
        rounds = []
        for k in range(1, n + 1):
            kw = dict(ttft=ttft, tpot=tpot, qps=qps) if cond == work_point else {}
            rounds.append(F.round_file(trial_dir, "c%d" % cond, k, cold=(k == 1), curve=cond, **kw))
        conds.append({"condition": cond, "kind": kind, "rounds": rounds})
    return conds


class SlaPlacementTest(EnvCase):
    def _project(self, name="slab"):
        p = self.project(name, slab_contract())
        F.setup(p)
        return p

    def _baseline_parts(self, p):
        t = flow.next_task(p)
        self.assertEqual((t["kind"], bool(t["context"]["baseline"])), ("execute", True))
        tid = t["ref"]
        acc = dict(F.seal_acc(p, tid, self.svc, full=True), small=F.small_accuracy(p.trial_dir(tid), 0.7))
        run = F.run_record(p, lease_of(p, tid), F.baseline_conditions(p.trial_dir(tid)),
                           steps=["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "cleanup"],
                           accuracy=acc)
        return t, run

    def _baseline(self, p):
        t, run = self._baseline_parts(p)
        r = F.submit_run(p, t, run)
        self.assertTrue(r["ok"] and r["result"]["ok"], r)
        return t["ref"]

    def test_harness_waiver_reuses_measured_data(self):
        """租约之后改过评分规则：没有豁免就判无效；人批准豁免后同一批测量数据能用于新评分。"""
        bad_proj = self._project("slab-no-waiver")
        t, run = self._baseline_parts(bad_proj)
        bad_proj.harness = "after-engine-edit"
        bad = F.submit_run(bad_proj, t, run)
        self.assertFalse(bad["result"]["ok"])
        self.assertTrue(any("tool_integrity" in e for e in bad["result"]["errors"]), bad["result"]["errors"])

        p = self._project("slab-waiver")
        t, run = self._baseline_parts(p)
        p.harness = "after-engine-edit"
        flow.waive_harness(p, t["ref"], "boss", "评分规则改了，测量数据复用")
        good = F.submit_run(p, t, run)
        self.assertTrue(good["ok"] and good["result"]["ok"], good)
        self.assertEqual(p.reg.meta_get("work_point"), 32)
        self.assertEqual(p.reg.meta_get("sla_missed")["work_point"], 32)
        row = p.reg.one("SELECT gate FROM gate_results WHERE trial_id=? AND gate='tool_integrity_waived'", t["ref"])
        self.assertIsNotNone(row)

    def test_baseline_without_sla_point_is_valid_and_picks_highest_qps(self):
        p = self._project()
        tid = self._baseline(p)
        self.assertEqual(p.reg.meta_get("work_point"), 32)  # c32 单卡 QPS 最高
        sm = p.reg.meta_get("sla_missed")
        self.assertEqual(sm["work_point"], 32)
        self.assertEqual(set(sm["metrics"]), {"ttft_ms", "tpot_ms"})
        self.assertEqual(p.reg.one("SELECT status FROM trials WHERE trial_id=?", tid)["status"], "scored")

        flow.next_task(p)  # 归档基线，立 champion
        s = flow.summary(p)
        self.assertIsNotNone(s["champion"])
        self.assertEqual(s["work_point"], 32)
        self.assertEqual(s["sla_missed"]["work_point"], 32)

    def test_experiment_missing_sla_is_not_vetoed(self):
        p = self._project("slab-exp")
        self._baseline(p)
        flow.next_task(p)  # 归档基线，发提案任务
        exp = {"ttft_ms": {"baseline": 1104.0, "range": [880, 920], "upper": 850, "basis": "相对基线改进"},
               "tpot_ms": {"range": [14.0, 15.0], "basis": "相对基线改进"}}
        cand = F.candidate(expected=exp)
        card = {"expected": exp,
                "acceptance": [{"metric": "ttft_ms", "op": "lt", "value": 950},
                               {"metric": "tpot_ms", "op": "within_pct", "value": 5}]}
        t = F.to_execute(p, cand=cand, card_=card)
        run = F.run_record(p, lease_of(p, t["ref"]),
                           conditions_at(p.trial_dir(t["ref"]), 32, 900.0, 14.5, 0.3),
                           steps=["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"])
        r = F.submit_run(p, t, run)
        self.assertTrue(r["ok"] and r["result"]["ok"], r)
        self.assertTrue(r["result"]["eligible"], r["result"]["reasons"])
        self.assertFalse([x for x in r["result"]["reasons"] if x.startswith("sla:")])

    def test_final_still_requires_sla(self):
        p = self._project("slab-final")
        self._baseline(p)
        flow.next_task(p)
        exp = {"ttft_ms": {"baseline": 1104.0, "range": [880, 920], "upper": 850, "basis": "相对基线改进"},
               "tpot_ms": {"range": [14.0, 15.0], "basis": "相对基线改进"}}
        t = F.to_execute(p, cand=F.candidate(expected=exp),
                         card_={"expected": exp,
                                "acceptance": [{"metric": "ttft_ms", "op": "lt", "value": 950},
                                               {"metric": "tpot_ms", "op": "within_pct", "value": 5}]})
        r = F.submit_run(p, t, F.run_record(p, lease_of(p, t["ref"]),
                                            conditions_at(p.trial_dir(t["ref"]), 32, 900.0, 14.5, 0.3),
                                            steps=["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"]))
        self.assertTrue(r["result"]["eligible"], r["result"]["reasons"])
        F.close_trial(p, adopt=True, experiences=[F.experience_entry()])

        flow.request_stop(p, "boss", "两个优化点做完了")
        n = flow.next_task(p)
        self.assertEqual(n["kind"], "plan_final", n)
        ch = p.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
        tid = p.reg.one("SELECT trial_id FROM adopted ORDER BY rowid LIMIT 1")["trial_id"]
        plan = {"trial_ids": [tid], "expected": {"ttft_ms": {"range": [880, 920], "basis_note": "单项之和只是上界"}},
                "ablations": [], "acceptance": [{"metric": "ttft_ms", "op": "lt", "value": 950},
                                                {"metric": "tpot_ms", "op": "within_pct", "value": 5}],
                "compare_to": ch, "artifacts": {"weights_sha256": F.W_SHA, "plugin_sha256": F.P_SHA}}
        self.assertTrue(write_submit(p, n, plan)["ok"])
        n = flow.next_task(p)
        self.assertEqual(n["kind"], "review_final", n)
        self.assertTrue(write_submit(p, n, {"decision": "approve", "reviewer": "se", "comments": "门槛没放宽"})["ok"])
        n = flow.next_task(p)
        self.assertEqual(n["kind"], "execute_final", n)
        ref = n["ref"]
        acc = dict(F.seal_acc(p, ref, self.svc, full=True), small=F.small_accuracy(p.root / "final", 0.7))
        run = F.run_record(p, lease_of(p, ref), conditions_at(p.root / "final", 32, 900.0, 14.5, 0.3),
                           steps=["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "cleanup"],
                           accuracy=acc)
        r = F.submit_run(p, n, run)
        self.assertFalse(r["result"]["eligible"])
        self.assertIn("sla:ttft_ms", r["result"]["reasons"])
        self.assertIn("sla:tpot_ms", r["result"]["reasons"])
        self.assertEqual(p.reg.one("SELECT status FROM finals ORDER BY id DESC LIMIT 1")["status"], "failed")


if __name__ == "__main__":
    unittest.main()
