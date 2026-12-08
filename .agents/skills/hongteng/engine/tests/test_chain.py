"""交互链：主会话记录、批量补记、幂等，以及页面把引擎事件和记录合并成一条时间线。"""
import json
import unittest

from engine import chain
from engine import cli
from engine import flow
from engine import webview
from engine.tests.helper import EnvCase


def run_cli(ctx, *args) -> int:
    return cli.main(list(args) + ["--project", str(ctx.root), "--skill-dir", str(ctx.skill_dir)])


class ChainTest(EnvCase):
    def test_record_single_and_idempotent(self):
        code = run_cli(self.ctx, "transmit", "--key", "e01", "--at", "2026-12-05T02:25:00+08:00",
                       "--from", "Sub-4", "--to", "主会话", "--channel", "消息", "--stage", "内环",
                       "--purpose", "报进度", "--payload", "c8 完成，进 c16", "--result", "不干预",
                       "--artifact", "trials/t001/run")
        self.assertEqual(code, 0)
        rows = chain.manual(self.ctx)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["from_who"], "Sub-4")
        self.assertEqual(rows[0]["to_who"], "主会话")
        self.assertEqual(rows[0]["at"], "2026-12-05T02:25:00+08:00")
        self.assertEqual(rows[0]["stage"], "内环")
        self.assertTrue(rows[0]["recorded_at"])

        before = flow.summary(self.ctx)
        self.assertEqual(run_cli(self.ctx, "transmit", "--key", "e01", "--from", "Sub-4", "--to", "主会话",
                                 "--purpose", "重跑同一条"), 0)
        self.assertEqual(len(chain.manual(self.ctx)), 1)  # key 相同，跳过
        self.assertEqual(before["tasks_issued"], flow.summary(self.ctx)["tasks_issued"])

    def test_batch_backfill_skips_existing_keys(self):
        path = self.ctx.root / "chain_batch.json"
        path.write_text(json.dumps([
            {"key": "e10", "at": "2026-12-05T00:34:51+08:00", "from": "主会话", "to": "引擎",
             "channel": "命令", "purpose": "拿下一步", "payload": "next", "result": "任务书 k001",
             "artifact": "tasks/k001.json", "stage": "立项"},
            {"key": "e11", "at": "2026-12-05T00:38:00+08:00", "time_note": "推定",
             "from": "主会话", "to": "Sub-1", "channel": "派发消息", "purpose": "复核环境",
             "payload": "tasks/k001.json", "result": "子代理接手", "artifact": "env.json",
             "stage": "立项"},
        ], ensure_ascii=False), encoding="utf-8")
        self.assertEqual(run_cli(self.ctx, "transmit", "--file", str(path)), 0)
        self.assertEqual(len(chain.manual(self.ctx)), 2)
        self.assertEqual(run_cli(self.ctx, "transmit", "--file", str(path)), 0)
        self.assertEqual(len(chain.manual(self.ctx)), 2)  # 两个 key 都已存在

    def test_bad_record_is_rejected_whole(self):
        self.assertEqual(run_cli(self.ctx, "transmit", "--from", "主会话", "--purpose", "缺 to"), 2)
        path = self.ctx.root / "chain_bad.json"
        path.write_text(json.dumps([
            {"key": "ok", "from": "主会话", "to": "引擎", "purpose": "合格"},
            {"key": "bad", "from": "主会话", "to": "引擎", "purpose": "时间没时区", "at": "2026-12-05T10:00:00"},
        ], ensure_ascii=False), encoding="utf-8")
        self.assertEqual(run_cli(self.ctx, "transmit", "--file", str(path)), 2)
        self.assertEqual(chain.manual(self.ctx), [])  # 整批不写

    def test_web_chain_merges_engine_events_and_manual(self):
        run_cli(self.ctx, "transmit", "--key", "e20", "--at", "2026-12-05T09:30:00+08:00",
                "--from", "主会话", "--to", "Sub-12", "--channel", "派发消息", "--stage", "内环",
                "--purpose", "派发干净基线", "--payload", "tasks/k003.json + 启动配置",
                "--result", "子代理接手", "--artifact", "tasks/k003.json")
        before = flow.summary(self.ctx)
        webview.render_web(self.ctx, "web")
        after = flow.summary(self.ctx)
        self.assertEqual(before, after)  # 渲染只读

        page = (self.ctx.root / "web" / "chain.html").read_text(encoding="utf-8")
        for word in ("交互链", "引擎事件", "主会话记录", "对象", "从 → 到", "传了什么", "落在哪", "距上条",
                     "下发任务书", "交回执", "发放卡槽", "评分与门禁",
                     "派发干净基线", "Sub-12", "12-05 09:30:00", "立项执行：基线"):
            self.assertIn(word, page)

        index = (self.ctx.root / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("chain.html", index)
        about = (self.ctx.root / "web" / "about.html").read_text(encoding="utf-8")
        self.assertIn("交互链怎么记", about)


if __name__ == "__main__":
    unittest.main()
