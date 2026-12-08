"""离线 web：从注册表生成，页面不读手写文档，也不改项目状态。"""
import unittest

from engine import cli
from engine import dialog as dialog_mod
from engine import fixtures as F
from engine import flow
from engine import webview
from engine.tests.helper import EnvCase, run_to_adoption, write_submit


class WebTest(EnvCase):
    def read(self, *parts) -> str:
        return self.ctx.root.joinpath("web", *parts).read_text(encoding="utf-8")

    def test_render_web_reads_registry_and_keeps_state(self):
        tid = run_to_adoption(self.ctx)
        before = flow.summary(self.ctx)
        index = webview.render_web(self.ctx, "web")
        after = flow.summary(self.ctx)

        self.assertTrue(index.is_file())
        self.assertEqual(before, after)  # 渲染是只读的，不发任务、不跳状态
        text = self.read("index.html")
        for word in ("结论", "走到哪一步", "现在在做什么", tid, "系统怎么运转", "实验结果", "符合预期"):
            self.assertIn(word, text)
        stage = self.read("stages", "1.html")
        for word in ("这个阶段怎么运转", "为什么这样做", "什么算成功", "当前进展", "内环一圈", "实验总结",
                     "SE 评估", "SE 整体分析 · 第 1 轮", "decode 计算"):
            self.assertIn(word, stage)
        trial = self.read("trials", tid + ".html")
        for word in ("候选提案", "为什么做这个实验", "预期对实际", "数据有效性门禁", "裁定", "实验结果",
                     "FO 的结论", "SE 评估总结", "评审与跟踪", "评审通过", "实验总结（FO 写）",
                     "为什么和预期一致或不一致", "这个实验总结的经验", "已入库"):
            self.assertIn(word, trial)
        about = self.read("about.html")
        for word in ("谁在做哪些事", "三个信任区", "一次循环", "SE 审批基线", "跟踪进展，管机时",
                     "SE（Strategist）", "FO（每个方向一个）", "hongteng-dialog"):
            self.assertIn(word, about)

    def test_dialog_messages_show_on_the_trial_page_and_the_chain(self):
        """Reviewer 和 FO 在对话服务器里的往来，试次页和交互链都看得到；渲染不改状态。"""
        tid = run_to_adoption(self.ctx)
        dialog_mod.append(self.ctx.root, tid, {"from": "Reviewer", "to": "FO（vllm）", "kind": "question",
                                               "text": "预热轮数为什么从 10 改到 30？"})
        dialog_mod.append(self.ctx.root, tid, {"from": "FO 对话分身（vllm）", "to": "Reviewer", "kind": "answer",
                                               "text": "基线 prof 里前 20 轮还在涨吞吐"})
        dialog_mod.append(self.ctx.root, tid, {"from": "FO（vllm）", "to": "Executor", "kind": "exec_request",
                                               "text": "往 8000 端口发 200 条，并发 32"})
        before = flow.summary(self.ctx)
        webview.render_web(self.ctx, "web")
        self.assertEqual(flow.summary(self.ctx), before)
        trial = self.read("trials", tid + ".html")
        for word in ("这个试次的对话（3 条）", "预热轮数为什么从 10 改到 30", "基线 prof 里前 20 轮还在涨吞吐",
                     "请 Executor 发请求", "微调建议"):
            self.assertIn(word, trial)
        chain = self.read("chain.html")
        for word in ("对话 3 条", "对话服务器", "Reviewer → FO（vllm）", "请 Executor 发请求", "评审方案",
                     "启动服务", "实验总结", "评估总结"):
            self.assertIn(word, chain)

    def test_rejected_proposal_says_why_on_the_first_screen(self):
        """评审拒绝的实验没有数据。第一屏用一句人话说为什么停，校验原文不上第一屏。"""
        t = F.round_openers(self.ctx)
        r = write_submit(self.ctx, t, [F.proposal(self.ctx)])
        self.assertEqual(len(r["result"]["admitted"]), 1, r)
        tid = r["result"]["admitted"][0]["trial_id"]
        n = flow.next_task(self.ctx)
        self.assertEqual(n["kind"], "review_card")
        self.assertTrue(write_submit(self.ctx, n, F.review_doc("reject", "预期区间没有依据，先补 prof 再提"))["ok"])
        webview.render_web(self.ctx, "web")
        trial = self.read("trials", tid + ".html")
        cut = trial.index("候选提案</h2>")  # 第一屏：结论、评审与跟踪、总结、经验、对话
        self.assertIn("为什么没有数据", trial[:cut])
        self.assertIn("Reviewer 拒绝了实验方案：预期区间没有依据，先补 prof 再提", trial[:cut])
        self.assertIn("评审拒绝", trial[:cut])  # 评审结论在第一屏
        self.assertIn("Reviewer 拒绝了实验方案", self.read("stages", "1.html"))

    def test_cli_web(self):
        run_to_adoption(self.ctx)
        code = cli.main(["web", "--project", str(self.ctx.root), "--skill-dir", str(self.ctx.skill_dir)])
        self.assertEqual(code, 0)
        self.assertTrue((self.ctx.root / "web" / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
