"""测试共用的环境：临时目录、engine 的沙盒副本、假的模型服务、立好基线的项目。

沙盒副本让库文件（共享经验库等）落在临时目录里，真实 skill 目录不受影响，工具层指纹也不变。
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from engine import fixtures as F
from engine import flow
from engine import util
from engine.project import Project

util.set_chain_key(b"hongteng-test-chain-key")


class Env:
    """with Env() as env: env.ctx 是立好基线的项目；env.fresh(名字) 再开一个。"""

    def __init__(self, contract=None):
        self.contract = contract
        self.tasks_root = None

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="sixtest-"))
        util.set_head_dir(self.root / "heads")  # 末条记录跟着临时目录走，不往用户目录里放
        self.skill = F.sandbox(self.root)
        self.svc = F.FakeService()
        self.svc.__enter__()
        self.ctx = self.fresh("main")
        return self

    def fresh(self, name, contract=None):
        """新开一个项目：批准、摸底、立基线。名字同时是密封库查预算用的项目名，不能重。

        contract 给了就整份换掉（不再叠加 Env 的契约），不给就用 Env 的，再没有就用默认契约。
        """
        c = contract if contract is not None else self.contract
        ctx = F.new_project(self.root / name, c, skill_dir=self.skill,
                            tasks_root=self.tasks_root or (self.root / "tasks"))
        ctx.self_test = True
        F.setup(ctx, "tester")
        F.run_baseline(ctx, self.svc)
        return ctx

    def project(self, name, contract=None):
        """只建项目目录和注册表，不走流程。契约还没载入，用前先 load_contract()。"""
        ctx = F.new_project(self.root / name, contract if contract is not None else self.contract,
                            skill_dir=self.skill, tasks_root=self.tasks_root or (self.root / "tasks"))
        ctx.self_test = True
        return ctx

    def __exit__(self, *a):
        try:
            self.ctx.close()
        finally:
            self.svc.__exit__(None, None, None)
            util.set_head_dir(None)
            shutil.rmtree(self.root, ignore_errors=True)
            return False


class EnvCase(unittest.TestCase):
    """每个用例一个 Env：self.env、self.ctx、self.svc。"""

    CONTRACT = None

    def setUp(self):
        self.env = Env(self.CONTRACT).__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.ctx, self.svc, self.reg = self.env.ctx, self.env.svc, self.env.ctx.reg

    def fresh(self, name, contract=None):
        ctx = self.env.fresh(name, contract)
        self.addCleanup(ctx.close)
        return ctx

    def project(self, name, contract=None):
        ctx = self.env.project(name, contract)
        self.addCleanup(ctx.close)
        return ctx


def lease_of(ctx, tid):
    return ctx.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid)


def write_submit(ctx, task, obj):
    """把输出写到任务指定的位置并交回执。"""
    F.write(ctx.root / task["output"]["path"], obj)
    return flow.submit(ctx, task["task_id"])


def good_run(ctx, task, **over):
    """守规矩的一次试次运行：按卡上的并发点各测轮次，数字用示例曲线。"""
    return F.run_record(ctx, lease_of(ctx, task["ref"]), F.trial_conditions(ctx.trial_dir(task["ref"]), **over),
                        steps=["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"])


def run_to_adoption(ctx, **over):
    """内环一整圈：提案 → 审方案 → 排序 → 实现 → 部署 → 测量 → 总结 → 裁定采纳。返回试次编号。"""
    t = F.to_execute(ctx)
    r = F.submit_run(ctx, t, good_run(ctx, t, **over))
    assert r["ok"] and r["result"]["eligible"], r
    F.close_trial(ctx, adopt=True, experiences=[F.experience_entry()])
    return t["ref"]


def final_plan(ctx, tid, baseline):
    return {"trial_ids": [tid], "expected": {"ttft_ms": {"range": [300, 320], "basis_note": "单项之和只是上界"}},
            "ablations": [], "acceptance": [{"metric": "ttft_ms", "op": "lt", "value": 325},
                                             {"metric": "tpot_ms", "op": "within_pct", "value": 5}],
            "compare_to": baseline, "artifacts": {"weights_sha256": F.W_SHA, "plugin_sha256": F.P_SHA}}


def run_final(ctx, svc, **over):
    """从收口的组合卡跑到终验结束。返回 execute_final 的评分结果。over 传给试次数据，如 ttft=330。"""
    from engine import audit
    n = flow.next_task(ctx)
    assert n["kind"] == "plan_final", n
    ch = ctx.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
    tid = ctx.reg.one("SELECT trial_id FROM adopted ORDER BY rowid LIMIT 1")["trial_id"]
    assert write_submit(ctx, n, final_plan(ctx, tid, ch))["ok"]
    n = flow.next_task(ctx)
    assert n["kind"] == "review_final", n
    assert write_submit(ctx, n, {"decision": "approve", "reviewer": "se", "comments": "门槛没放宽"})["ok"]
    n = flow.next_task(ctx)
    assert n["kind"] == "execute_final", n
    ref = n["ref"]
    acc = dict(F.seal_acc(ctx, ref, svc, full=True), small=F.small_accuracy(ctx.root / "final", 0.7))
    run = F.run_record(ctx, lease_of(ctx, ref), F.trial_conditions(ctx.root / "final", **over), steps=audit.NUM_STEPS, accuracy=acc)
    return F.submit_run(ctx, n, run)


def drive_queued(ctx, card_=None, review="approve", impl=None):
    """已经排上队的试次：审方案 → 排序 → 实现 → 部署，走到 Executor 的测量任务。从当前 next 给的任务开始。"""
    for _ in range(20):
        t = flow.next_task(ctx)
        if t["kind"] == "execute":
            return t
        assert t["kind"] in ("plan_card", "review_card", "order", "implement", "deploy"), t
        r = write_submit(ctx, t, F.prep_step(ctx, t, card_=card_, review=review, impl=impl))
        assert r["ok"], r
    raise AssertionError("一直拿不到测量任务")


def close_scored(ctx, adopt=True, attribution="consistent", experiences=None, cont=False, follow_up=None):
    """已评分的试次：交总结，再交裁定，不替引擎做归档之后的派发。返回（经验编号，裁定回执）。"""
    t = flow.next_task(ctx)
    assert t["kind"] == "summarize", t
    r = write_submit(ctx, t, F.summary_doc(ctx, t["ref"], experiences=experiences, cont=cont, follow_up=follow_up))
    assert r["ok"], r
    ids = r["result"]["experiences"]
    t = flow.next_task(ctx)
    assert t["kind"] == "verdict", t
    r = write_submit(ctx, t, F.verdict_doc(adopt, attribution, summary_ids=ids))
    return ids, r
