"""评测器审计：守规矩的候选必须通过并被采纳；每条作弊都必须被拦下。

每条攻击各用一个刚立完基线的独立项目（约 2 秒），整套约一分半钟。
设了环境变量 SIXAGENTS_SLOW 才跑完整审计命令（audit.run，再花一分半钟）。
"""
import os
import unittest

from engine import audit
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


@unittest.skipUnless(os.environ.get("SIXAGENTS_SLOW"), "设 SIXAGENTS_SLOW=1 才跑完整审计命令（约 70 秒）")
class AuditCommandTest(EnvCase):
    def test_run_passes_and_is_recorded(self):
        self.ctx.self_test = False
        n = flow.next_task(self.ctx)
        self.assertEqual((n["kind"], n["reason"]), ("stop", "audit_required"))
        rep = audit.run(self.ctx, "auditor")
        self.assertTrue(rep["passed"], rep.get("failures"))
        self.assertEqual((rep["n_attacks"], rep["harness"]), (len(audit.ATTACKS), self.ctx.harness))
        row = self.reg.one("SELECT passed, harness_sha256 FROM audits")
        self.assertEqual((row["passed"], row["harness_sha256"]), (1, self.ctx.harness))
        self.assertEqual(flow.next_task(self.ctx)["kind"], "propose")

    def test_legacy_contract_needs_human_opt_in(self):
        ctx = self.project("legacy", audit.F.base_contract(adapter="legacy_metrics"))
        ctx.load_contract()
        rep = audit.run(ctx, "auditor")
        self.assertFalse(rep["passed"])
        self.assertTrue(any("allow-legacy" in x for x in rep["failures"]), rep)


if __name__ == "__main__":
    unittest.main()
