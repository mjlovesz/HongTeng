# SixAgents 仓库

推理性能调优任务使用 SixAgents skill。先读 `.agents/skills/SixAgents/SKILL.md`，主会话担任 Operator，用 `.agents/skills/SixAgents/engine/cli.py` 驱动流程，按引擎发出的任务书派发子代理。人只在停点上做批准，不启动 python。

生成器清单在 `.agents/skills/SixAgents/roles/fo/registry.md`，可以增减，主流程不写死任何生成器。

`engine/` 是编排器、评分器、门禁和注册表。改它要人审代码，改完重跑评测器审计。

路径一律用正斜杠。文档用中文，句子写短，不用比喻。
