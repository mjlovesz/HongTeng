"""契约校验与冻结。"""
import unittest

from engine import contract as C
from engine import fixtures as F
from engine.flow import FlowError
from engine.tests.helper import EnvCase


class ValidateTest(unittest.TestCase):
    def errors(self, **over):
        return C.validate(F.base_contract(**over))

    def test_fixture_is_valid(self):
        self.assertEqual(self.errors(), [])

    def test_required_keys(self):
        c = F.base_contract()
        del c["slots"]
        self.assertEqual(C.validate(c), ["契约 缺少 slots"])
        self.assertEqual(C.validate([]), ["契约 要是映射"])
        self.assertTrue(C.validate(None))

    def test_repeats_and_versions(self):
        self.assertTrue(any("repeats_formal" in x for x in self.errors(workload={**F.base_contract()["workload"], "repeats_formal": 2})))
        self.assertTrue(any("repeats_min" in x for x in self.errors(gates={"error_rate_max": 0.0, "repeats_min": 2})))
        self.assertTrue(any("version" in x for x in self.errors(version=0)))
        self.assertTrue(any("approved_by" in x for x in self.errors(approved_by="agent")))

    def test_slots_do_not_overlap(self):
        s = F.base_contract()["slots"]
        both = dict(s[1], cards=[0, 1, 2, 3], ports=[8000, 8003])
        e = self.errors(slots=[s[0], both])
        self.assertTrue(any("同一张卡" in x for x in e) and any("端口段" in x for x in e), e)

    def test_slot_cpus_do_not_overlap(self):
        """cpus 可选。写了就是非空的 CPU 核号列表，卡槽之间不能重叠。"""
        s = F.base_contract()["slots"]
        a, b = dict(s[0], cpus=[0, 1, 2]), dict(s[1], cpus=[3, 4, 5])
        self.assertEqual(self.errors(slots=[a, b]), [])
        self.assertEqual(self.errors(slots=[a, s[1]]), [])
        self.assertTrue(any("同一个 CPU 核" in x for x in self.errors(slots=[a, dict(b, cpus=[2, 4])])))
        for bad in ([], [0, "x"], [-1]):
            self.assertTrue(any("cpus 要是非空的 CPU 核号列表" in x for x in self.errors(slots=[dict(a, cpus=bad), b])), bad)

    def test_goal_and_metrics(self):
        e = self.errors(goal={"primary": "nope", "sla": {"also_nope": 1}, "targets": {"x": 2}})
        self.assertEqual(len(e), 3, e)
        self.assertTrue(any("direction" in x for x in self.errors(metrics={"ttft_ms": {"direction": "up"}})))

    def test_accuracy_must_be_sealed(self):
        e = self.errors(sealed_payloads=["full_v1"])
        self.assertEqual(e, ["密封载荷 mid_v1 要列进 sealed_payloads"])
        self.assertEqual(self.errors(sealed_payloads=["full_v1", "mid_v1"], accuracy=None), [])

    def test_adapter_and_boundary(self):
        self.assertTrue(any("adapter" in x for x in self.errors(adapter="per_request")))
        self.assertTrue(any("boundary.quant" in x for x in self.errors(boundary={"params": True})))
        self.assertTrue(any("hit_rate_window" in x for x in self.errors(workload={**F.base_contract()["workload"], "hit_rate_window": [0.5, 0.4]})))


class FrozenTest(EnvCase):
    def test_editing_contract_after_approval_is_rejected(self):
        p = self.ctx.contract_path()
        p.write_text(p.read_text(encoding="utf-8") + "\n# 多写一行注释也不行\n", encoding="utf-8")
        from engine import flow
        with self.assertRaises(C.ContractError):
            flow.next_task(self.ctx)

    def test_new_version_rebaselines(self):
        from engine import flow
        stale = flow.next_task(self.ctx)  # 内环已经发出去一个提案任务
        self.assertEqual(stale["kind"], "propose")
        c = F.base_contract(version=2)
        c["workload"]["output_len"] = 201
        F.write(self.ctx.contract_path(), c)
        s = flow.approve_contract(self.ctx, "boss")
        self.assertEqual((s["phase"], s["trials"]["archived"]), ("setup", 1))
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "execute")
        self.assertTrue(n["context"]["baseline"])
        self.assertEqual(self.reg.one("SELECT status FROM tasks WHERE task_id=?", stale["task_id"])["status"], "cancelled")

    def test_baseline_launch_and_env_live_in_the_contract(self):
        """契约可以写基线的启动参数和环境变量，采基线的任务书带上它们。
        SE 审基线要补场景时只能改这两项和测试条件：改了就是口径变了，引擎要求重采基线。"""
        from engine import flow
        from engine.registry import jload
        ctx = self.fresh("baseline-launch", F.base_contract(
            baseline={"launch": {"max-num-seqs": 64}, "env": {"VLLM_USE_V1": "1"}}))
        base = ctx.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
        spec = jload(ctx.reg.one("SELECT spec FROM tasks WHERE kind='execute' AND ref=?", base)["spec"])
        self.assertEqual((spec["context"]["baseline_launch"], spec["context"]["baseline_env"]),
                         ({"max-num-seqs": 64}, {"VLLM_USE_V1": "1"}))
        self.assertIn("按契约 baseline 的启动参数", "".join(spec["todo"]))
        bad = F.base_contract(baseline={"launch": {"max-num-seqs": [1, 2]}, "foo": 1})
        self.assertTrue(any("baseline.launch" in x for x in C.validate(bad)), C.validate(bad))
        self.assertTrue(any("只能写 launch 和 env" in x for x in C.validate(bad)), C.validate(bad))
        flow.next_task(ctx)  # 内环的任务发出去，等会儿看它被作废
        c = F.base_contract(version=2, baseline={"launch": {"max-num-seqs": 128}, "env": {"VLLM_USE_V1": "1"}})
        F.write(ctx.contract_path(), c)
        flow.approve_contract(ctx, "boss")
        self.assertEqual(flow.summary(ctx)["phase"], "setup")
        n = flow.next_task(ctx)
        self.assertEqual((n["kind"], n["context"]["baseline"]), ("execute", True))
        self.assertEqual(n["context"]["baseline_launch"], {"max-num-seqs": 128})

    def test_rebaseline_rejects_stale_trials(self):
        """口径变了之后，还没上机的旧试次连同候选作废；已在机器上跑的不动。"""
        from engine import flow
        queued = flow.next_task(self.ctx)
        self.assertEqual(queued["kind"], "propose")
        F.write(self.ctx.root / queued["output"]["path"], [F.proposal(self.ctx)])
        self.assertTrue(flow.submit(self.ctx, queued["task_id"])["ok"])  # 提案交上去，试次排队
        c = F.base_contract(version=2)
        c["goal"]["targets"]["ttft_ms"] = 290
        F.write(self.ctx.contract_path(), c)
        flow.approve_contract(self.ctx, "boss")
        n = flow.next_task(self.ctx)
        self.assertTrue(n["context"]["baseline"])
        stale = self.reg.all("SELECT kind, status FROM trials WHERE kind='normal'")
        self.assertEqual([r["status"] for r in stale], ["rejected"])

    def test_version_must_increase(self):
        from engine import flow
        c = F.base_contract()
        c["goal"]["targets"]["ttft_ms"] = 290
        F.write(self.ctx.contract_path(), c)
        with self.assertRaises(FlowError):
            flow.approve_contract(self.ctx, "boss")

    def test_approver_required(self):
        from engine import flow
        with self.assertRaises(FlowError):
            flow.approve_contract(self.ctx, "  ")
        with self.assertRaises(FlowError):
            flow.add_budget(self.ctx, 10, "", "why")
        with self.assertRaises(FlowError):
            flow.add_budget(self.ctx, -5, "boss", "why")


if __name__ == "__main__":
    unittest.main()
