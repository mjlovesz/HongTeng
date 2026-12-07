"""离线 web：从注册表生成，页面不读手写文档，也不改项目状态。"""
import unittest

from engine import cli
from engine import flow
from engine import webview
from engine.tests.helper import EnvCase, run_to_adoption


class WebTest(EnvCase):
    def test_render_web_reads_registry_and_keeps_state(self):
        tid = run_to_adoption(self.ctx)
        before = flow.summary(self.ctx)
        index = webview.render_web(self.ctx, "web")
        after = flow.summary(self.ctx)

        self.assertTrue(index.is_file())
        self.assertEqual(before, after)  # 渲染是只读的，不发任务、不跳状态
        text = index.read_text(encoding="utf-8")
        for word in ("结论", "走到哪一步", "现在在做什么", tid, "系统怎么运转"):
            self.assertIn(word, text)
        stage = (self.ctx.root / "web" / "stages" / "1.html").read_text(encoding="utf-8")
        for word in ("这个阶段怎么运转", "为什么这样做", "什么算成功", "当前进展"):
            self.assertIn(word, stage)
        trial = (self.ctx.root / "web" / "trials" / (tid + ".html")).read_text(encoding="utf-8")
        for word in ("候选提案", "为什么做这个实验", "预期对实际", "数据有效性门禁", "裁定"):
            self.assertIn(word, trial)
        about = (self.ctx.root / "web" / "about.html").read_text(encoding="utf-8")
        for word in ("谁在做哪些事", "三个信任区", "一次循环"):
            self.assertIn(word, about)

    def test_cli_web(self):
        run_to_adoption(self.ctx)
        code = cli.main(["web", "--project", str(self.ctx.root), "--skill-dir", str(self.ctx.skill_dir)])
        self.assertEqual(code, 0)
        self.assertTrue((self.ctx.root / "web" / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
