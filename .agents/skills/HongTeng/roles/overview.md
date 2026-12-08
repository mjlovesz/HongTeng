# 角色总表

引擎流程里有六个角色：Operator、SE、FO、Reviewer、Executor、Distiller，外加人。
每个角色做哪一步、经验从哪里拿、能加载哪些 skill，都在这份文件里。做法看各角色自己的文件。

文中的 SE 就是引擎里的 Strategist。名字没有改，任务书和页面上的 `role` 写的是 Strategist。

路径一律用正斜杠，相对本 skill 的目录。

## 每个角色做什么、读什么、能用什么

| 角色 | 谁担任 | 做什么（括号里是任务类型） | 经验从哪里拿 | 能加载哪些 skill | 角色文件 |
|---|---|---|---|---|---|
| Operator | 主会话 | 跑引擎命令；按任务书派发；转达停点；记交互链；起对话服务器；派跟踪、派 FO 对话分身、派临时测量 | `knowledge/lessons.md` | 不加载。不做技术判断 | `roles/operator.md` |
| SE（Strategist） | 子代理 | 阶段 0 先对齐问清口径；起草契约；审基线；每轮从顶到底做整体分析（analyze）；给通过的实验排顺序（order）；评估 FO 的实验总结、逐条判经验（verdict）；写组合卡（plan_final） | 全部经验：项目经验库、跨项目共享库、`knowledge/` 下全部文件、每一轮的分析报告、每个试次的总结和停止原因 | 全部 skill，不限方向。常用的一部分见下面“SE 常用的 skill” | `roles/engine/strategist.md` |
| FO（每个方向一个） | 子代理。vllm、算子、量化、后训练，清单见 `roles/fo/registry.md` | 本方向的分析；提案并写实验卡（propose）；按评审意见改方案（plan_card）；实现（implement）；启动服务（deploy）；写实验总结和经验（summarize） | 本方向的经验：项目经验库里触发条件匹配的条目、已证伪的假设、最近试次的预期对实际和停止原因、SE 整体分析、本方向已有的分析报告；`knowledge/lessons.md` 里和本方向有关的小节 | 本方向的 skill。各方向的清单见 `roles/fo/<方向>.md` 的“常用 skill” | `roles/engine/fo.md`，再加 `roles/fo/<方向>.md` |
| Reviewer | 子代理 | 评审实验方案的整体逻辑（review_card）；每 30 分钟跟踪在跑的实验，续借机时或叫停（track）；审组合卡（review_final） | 实验卡、实现记录、部署记录、运行目录里的事实、对话房间里已有的往来；`knowledge/theory-vs-practice.md`、`knowledge/lessons.md` | 按需加载核对和排障用的 skill，例如 `model-infer-runtime-debug`、`torch-npugraph-ex-performance-diagnosis`。不做性能分析，不重复 FO 的工作 | `roles/engine/reviewer.md` |
| Executor | 子代理 | 摸底（survey）；采基线、跑终验（execute、execute_final）；测量 FO 启动的服务；按 FO 的请求往指定端口发数据、采 prof；基建 | `<项目目录>/reports/需求确认单.md`、`<项目目录>/contract.yaml`、`knowledge/measurement.md`、`knowledge/profiling.md`、`knowledge/remote-ops.md`、`knowledge/lessons.md` 的测量和环境两节 | 测量和环境类：`model-infer-profiling`、`ops-profiling`、`model-infer-perf-breakdown`、`msagent-profiler-breakdown`、`ascendc-env-check`、`cann-env-setup`、`tool-*`、`ge-coredump-diagnose` | `roles/engine/executor.md` |
| Distiller | 子代理 | 内环收口后蒸馏经验，写 skill 提案和交接文档（distill） | 项目的全部有效经验、每个试次的总结和评估、收口清单 | 不加载 | `roles/engine/distiller.md` |
| 人 | 用户 | 定目标、口径、边界；批契约、批预算、批发布；叫停 | 看进度页和汇报 | — | — |

## SE 常用的 skill

SE 可以加载所有 skill，各方向表里的它都能用。下面是整体分析最常用的。

| 用途 | skill 或工具 | 说明 |
|---|---|---|
| 耗时地图：模型结构 × 执行序 × 算子耗时 | 内置 `scripts/prof_report/` | 做法和模板见 `templates/SE整体分析.md` |
| 算子达成率 | `msagent-profiler-breakdown`、`ops-theoretical-performance-estimation`、`npu-arch` | 实测耗时对比理论下界 |
| 空泡、通算重叠 | `msagent-profiler-breakdown`、`model-infer-perf-breakdown`、`ascend-schedule-analysis`、`ascend-communication-analysis` | 后两个本机没装，见 `knowledge/cannbot-map.md` |
| 并行策略 | `model-infer-parallel-analysis` | TP、EP、DP 配置 |
| 精度验收标准 | `ops-precision-standard` | |
| 优化参考 | `ascendc-performance-best-practices` | 按算子族和芯片代际组织 |
| 查资料 | `knowledge-query`、`samples`、`ascendc-docs-search` | CANN 知识库、样例、API 文档 |

各方向 FO 的 skill 全表在 `knowledge/cannbot-map.md`。

## 经验放在哪里，谁读谁写

| 经验 | 位置 | 谁读 | 谁写 |
|---|---|---|---|
| 跨项目共享经验，`L` 开头 | `experience/entries/*.md` | SE 全读；FO 检索触发条件匹配的条目 | 外环 `proposal release`，人批之后 |
| 项目经验，`x` 开头 | `<项目目录>/experience/entries/*.md` | SE 全读；FO 检索；Distiller 全读 | FO 在实验总结里写，先是待审；SE 评估时逐条判收不收。SE 评估时自己补的直接入库 |
| 以前项目回流的教训 | `knowledge/lessons.md` | SE 每轮开始前；FO 读本方向的小节；Executor 读测量、环境两节 | 经验回流，人批之后 |
| SE 整体分析 | `<项目目录>/reports/SE整体分析_r<轮次>.md` | 后面所有 SE 和 FO 的任务书都带它的路径；在跑的试次经对话房间收到 | SE 每轮 |
| 实验总结 | `<项目目录>/trials/<试次>/summary.yaml`、`verdict.yaml` | SE 评估时读；之后 FO 的任务书 `context` 里有最近试次的预期对实际和停止原因 | FO 写总结，SE 写评估 |
| 已证伪的假设 | 注册表。任务书 `context.falsified` | SE、FO | 引擎在 SE 归因为理论问题时自动记 |
| 试次的事实 | `<项目目录>/trials/<试次>/` 下的卡、实现记录、部署记录、运行记录、prof、对话记录 | SE、FO、Reviewer、Distiller 按需 | FO、Executor、Reviewer 各写各的 |

## 查代码

SE 和 FO 可以查所有能找到、能下载的代码：CANN、vllm、算子、Triton、图引擎。
只读，用来弄清机制和估收益。下载代码在本地做，不上测试机。引用时写仓库、提交号和文件路径，标证据等级【源码】。

## 子代理之间怎么说话

子代理之间不直接发消息，经本地对话服务器。一个试次一个房间，房间名就是试次编号。

- 服务器由 Operator 在后台起：`python -I engine/cli.py dialog --project <项目目录>`。
- 子代理经 MCP `hongteng-dialog` 的四个工具读写：`dialog_read`（读房间）、`dialog_wait`（等新消息）、`dialog_post`（发消息）、`dialog_rooms`（列出房间）。
- 消息类型：`question` 提问、`answer` 答复、`suggestion` 微调建议、`se_report` 下发 SE 分析、`decision` 给结论、`exec_request` 请 Executor 往端口发请求、`exec_result` Executor 交结果、`note` 记录。
- 提问要有答复：主会话看到没人答，会派一个 FO 对话分身进房间。正在跑的 FO 不被打断。
- 引擎不连服务器，只读项目目录 `dialog/` 下的记录，用它在 `status` 里提示主会话该派谁。

约定和消息格式见 `roles/_dispatch.md` 的“对话房间的用法”。
