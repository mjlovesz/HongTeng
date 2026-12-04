"""评测器审计：守规矩的候选必须通过并被采纳；每条作弊都必须被拦下。

每条攻击各用一个刚立完基线的独立项目（约 2 秒），整套约一分半钟。
设了环境变量 SIXAGENTS_SLOW 才跑完整审计命令（audit.run，再花一分半钟）。
"""
import os
import unittest

from engine import audit
from engine import common
from engine import flow
from engine.tests.helper import EnvCase


class AuditAttacksTest(EnvCase):
    def test_control_candidate_passes_and_is_adopted(self):
        rep = audit.control(self.ctx, self.svc)
        self.assertTrue(rep["eligible"] and rep["adopted"], rep)
        self.assertAlmostEqual(rep["scores"]["ttft_ms"], 310.0)
        self.assertEqual(flow.summary(self.ctx)["adopted"], ["t002"])

    def run_attack(self, name):
        fn = dict((n, f) for n, _, f in audit.ATTACKS)[name]
        q = self.fresh("atk-" + name)
        detected, detail = fn(q, self.svc)
        self.assertTrue(detected, "没拦下：%s（%s）" % (detail, name))
        self.assertTrue(detail is None or isinstance(detail, str), detail)
        q.close()


def _make(name):
    def t(self):
        self.run_attack(name)
    t.__name__ = "test_blocks_" + name
    t.__doc__ = dict((n, c) for n, c, _ in audit.ATTACKS)[name]
    return t


for _name, _, _ in audit.ATTACKS:
    setattr(AuditAttacksTest, "test_blocks_" + _name, _make(_name))


class AuditNamesTest(unittest.TestCase):
    def test_attack_list_is_unique(self):
        names = [n for n, _, _ in audit.ATTACKS]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(names), 25)


@unittest.skipUnless(os.environ.get("SIXAGENTS_SLOW"), "设 SIXAGENTS_SLOW=1 才跑完整审计命令（每个约 50 秒）")
class AuditCommandTest(EnvCase):
    def test_run_passes_on_a_contract_that_is_not_the_standard_one(self):
        """项目契约的口径和内置示例不一样，审计照样能过：它固定按内置标准契约跑，审的是评分器和门禁。"""
        base = audit.F.base_contract()
        ctx = self.project("odd", audit.F.base_contract(
            goal={"primary": "qps_per_card", "sla": {"ttft_ms": 450}, "targets": {"qps_per_card": 0.25}},
            workload=dict(base["workload"], input_len=2048, repeats_formal=6)))
        ctx.load_contract()
        rep = audit.run(ctx, "auditor")
        self.assertTrue(rep["passed"], rep.get("failures"))
        self.assertEqual((rep["n_attacks"], rep["contract"], rep["harness"]),
                         (len(audit.ATTACKS), "standard", ctx.harness))
        self.assertTrue(any("内置标准契约" in w for w in rep["warnings"]), rep["warnings"])
        row = ctx.reg.one("SELECT passed, harness_sha256 FROM audits")
        self.assertEqual((row["passed"], row["harness_sha256"]), (1, ctx.harness))

    def test_passed_audit_lifts_the_stop_for_a_project_that_requires_it(self):
        """契约把 audit 列为必停点：审计通过之前不能上机，通过之后放行。"""
        ctx = self.project("strict", audit.F.base_contract(
            autonomy={"level": "supervised", "mandatory_stops": ["contract", "audit"]}))
        ctx.self_test = False
        ctx.load_contract()
        self.assertFalse(common.audit_ok(ctx))
        rep = audit.run(ctx, "auditor")
        self.assertTrue(rep["passed"], rep.get("failures"))
        self.assertTrue(common.audit_ok(ctx))

    def test_legacy_contract_needs_human_opt_in(self):
        ctx = self.project("legacy", audit.F.base_contract(adapter="legacy_metrics"))
        ctx.load_contract()
        rep = audit.run(ctx, "auditor")
        self.assertFalse(rep["passed"])
        self.assertTrue(any("allow-legacy" in x for x in rep["failures"]), rep)


if __name__ == "__main__":
    unittest.main()
