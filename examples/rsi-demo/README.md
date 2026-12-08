# RSI 演示项目

用 `engine/fixtures.py` 的假服务和示例数据走完一遍真实流程：立项 → 内环 → 收口 → 外环 → 完成。
页面由 `engine/webview.py` 从注册表生成，和真实项目用同一个渲染器。

数据是示例量级，不是实测。

内环走四轮，把新流程里的几种情况都演一遍：

| 轮 | 实验 | 结果 |
|---|---|---|
| 1 | t002 图模式改为分段捕获 | 符合预期，采纳 |
| 2 | t003 只融合 RMSNorm 算子 | 没效果，归因为理论问题 |
| 3 | t004 分段捕获、预热加到 200 轮 | Reviewer 先微调预期区间，上机后续借 10 分钟，符合预期，采纳 |
| 3 | t005 整图捕获、预热加到 400 轮 | 跑偏：实际在改通信后端，Reviewer 叫停并释放卡 |
| 4 | t006 通信后端换成 UCX | 评审拒绝，没上机 |

t004 和 t005 是同一个方向的两个递进实验，在同一轮里并行推进。评审的提问、答复、微调建议、
Executor 的请求记在 `project/dialog/` 下，和真实项目里子代理经 MCP 发出的一样。

## 看页面

直接打开 `project/web/index.html`，或在仓库根目录起静态服务：

```bash
python -m http.server 8791 --bind 127.0.0.1 --directory examples/rsi-demo/project/web
```

- `index.html`：结论、走到哪一步、现在在做什么、试次、最近事件
- `stages/0..4.html`：每个阶段在干什么、为什么这样做、什么算成功、当前进展。
  内环页有实验总结表和每轮的 SE 整体分析
- `trials/<id>.html`：单个实验。第一屏是实验结果、FO 的结论、裁定、SE 评估；
  往下是评审与跟踪、实验总结、经验、这个试次的对话、预期对实际、门禁、运行记录
- `chain.html`：交互链。引擎事件、对话服务器的消息、主会话的补记按时间合并
- `about.html`：系统怎么运转、谁在做哪些事、信任区、命令

## 重新生成

```bash
python -I examples/rsi-demo/build.py
```

脚本会先清掉 `project/`、`tasks/`、`skill/`、`heads/`，再用 fixtures 重建，最后调用
`cli.py web` 生成页面。`tasks/` 和 `heads/` 不进 git。

真实项目不用这个脚本：主会话用 `engine/cli.py` 驱动，生成页面用

```bash
python -I .agents/skills/hongteng/engine/cli.py web --project <项目目录>
```
