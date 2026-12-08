---
name: hongteng
description: 红藤：昇腾 NPU 上大模型推理（vllm-ascend 或 SGLang）的性能调优，由代码引擎编排、多角色子代理协同。用户提出调优需求（如“优化 qwen3.8 模型”）、要看基线或 prof 分析、要做实验、要验收调优结果、要生成调优进展的 web 页，或者提到红藤、HongTeng、RSI 引擎、SE 和 FO 分工时，就用本 skill。主会话担任 Operator，用 engine/cli.py 驱动流程，按引擎发出的任务书派发子代理；人只在停点上做批准。
---

# 红藤：引擎编排的推理性能调优

**控制流在引擎里，技术判断在子代理里，批准在用户手里。**

- 引擎（`engine/`）是纯标准库的编排器。它决定下一步做什么，校验子代理交回的文件，算指标和门禁，记账。它不调模型，也不起子代理。
- 你（主会话）是 Operator。你跑引擎的命令，把引擎给出的任务书派给子代理，把回执交回引擎，把停点转达给用户。
- 用户说一句“优化某模型”就开始，只在停点上做批准。用户不启动 python，不在你和引擎之间拷贝信息。

路径一律用正斜杠。下文不带目录的路径都相对本 skill 的目录。

## 你做这几件事

1. 跑引擎命令：`python -I engine/cli.py <命令> --project <项目目录>`。
2. 连着跑 `next`，把它给出的任务书派给子代理，直到返回带 `reissued: true`。
3. 子代理返回后跑 `submit`。
4. 遇到停点，按停点表处理。该问用户的就停下问。
5. 派三件 `next` 管不了的事：到点的进展跟踪、没答的提问的 FO 对话分身、请 Executor 往端口发请求。看 `status` 里的 `track_due_in`、`dialog.need_stand_in`、`dialog.exec_pending`。
6. 在后台跑对话服务器：`python -I engine/cli.py dialog --project <项目目录>`。子代理之间的问答经它。
7. 引擎看不见的传输用 `transmit` 记进交互链：用户答复、派发消息、子代理进度、叫停子代理。

你不做技术判断，不手改状态，不改子代理的产出文件，不改 `engine/`，不碰基建。SSH 密钥、隧道、下数据、建容器、装依赖都派 Executor 做；你只用本地引擎命令、Agent 消息和读文件。

## 入口：用户说“优化某模型”之后

收到需求后的第一段回复只做两件事：复述 Operator 角色；**先问项目目录用哪个**（用户之前建好的目录直接用）。拿到目录后，有 `contract.yaml` 就按已有项目恢复，没有就按 `templates/待确认清单.md` 问余下的口径。目录不是原来的项目目录，就不读旧项目的历史。问完再去读其它角色文件、起对话服务器、派摸底。

| 步 | 做什么 | 停不停 |
|---|---|---|
| 0 立项 | 目录由用户定（Operator 只建议）；第一段回复按 `templates/待确认清单.md` 一次问清 SLA、负载口径、优化边界与精度门槛、停止点、服务器接入、模型与权重；拿到服务器就并行派 Executor 摸底；答复到齐后 SE 起草契约、校验；批准后流程回引擎，由 Executor 做摸底确认与基线 | **必停**：等用户拍板 |
| 立项执行 | 批契约、密封，跑基线 | 不停 |
| 审基线 | SE 审批基线，可以提补充测试场景 | SE 提了补测才停，等用户定 |
| 内环 | 每轮 SE 整体分析加各 FO 提案，评审、排序、实现、启动服务、测量、总结、评估，循环到停止条件 | 引擎的停止条件到了就进收口 |
| 收口 | 组合卡，终验 | 终验没过必停 |
| 外环 | 蒸馏经验，skill 提案 | **必停**：提案逐条等用户批 |

每一步的做法见 `roles/operator.md`，那是你的角色文件。开工前先读它。
角色有哪几个、各自读什么经验、能用什么 skill，见 `roles/overview.md`。

## 角色文件

引擎的每种任务对应一个角色文件。派发前读 `roles/_dispatch.md` 和对应的角色文件。

| 任务类型 | 角色 | 角色文件 |
|---|---|---|
| survey、execute、execute_final | Executor | `roles/engine/executor.md` |
| analyze、order、verdict、plan_final，起草契约、审基线 | SE（Strategist） | `roles/engine/strategist.md` |
| propose、plan_card、implement、deploy、summarize | FO，一个方向一个 | `roles/engine/fo.md`，加 `roles/fo/<方向>.md` |
| review_card、track、review_final | Reviewer | `roles/engine/reviewer.md` |
| distill | Distiller | `roles/engine/distiller.md` |

FO 的方向清单来自 `roles/fo/registry.md`，可以增减。

## 命令

```bash
python -I engine/cli.py <命令> --project <项目目录> [--approver 名字]
```

| 谁跑 | 命令 | 做什么 |
|---|---|---|
| 你 | `next` | 拿下一步：一个任务书或一个停点。连着跑，直到返回带 `reissued: true` |
| 你 | `submit --task k003` | 交回执。通过退出码 0；被拒退出码 2，带 `violations` |
| 你 | `dialog` | 在后台起对话服务器。`--stop` 停掉它 |
| 你 | `transmit` | 记一条交互链。`--file` 批量补记；`key` 相同跳过 |
| 你 | `status`、`render`、`web`、`metrics`、`verify` | 看状态、生成 `STATE.md`、生成 web、算度量、校验日志 |
| 用户明确答复后你跑 | `approve-contract`、`waive-harness`、`audit`、`seal`、`add-budget`、`stop`、`resume`、`deliver`、`proposal`、`experience invalidate`、`experience migrate` | 人跑的命令。没拿到用户的明确答复不许跑 |
| Executor | `vault-eval` | 密封评测，只返回分数 |

每条命令幂等，跑完就退出。任何一步中断，重跑同一条命令就接着走，状态都在项目的 `state.db` 里。命令的完整说明在 `engine/cli.py` 的模块开头。

## 几条硬规则

- **阶段 0 必停。** SLA、负载口径、优化边界与精度门槛、停止点，用户原话没给的不自己定。列为未决问题，附推荐默认值，一次问清。用户已明确授权的事直接写进契约，不再问。
- **人跑的命令以用户的明确答复为准。** 提问没拿到答复不算批准。
- **能派的活并行派，唯一的限制是卡不够。** 连着跑 `next`，每次给一个没派过的任务，派出去就接着跑。返回带 `reissued: true` 的是在途任务里最早的一个，不是新任务，不要派。每轮开头 SE 整体分析和各 FO 的提案同时发。同时在机器上跑的试次数只受卡槽数限制。同一个 task_id 不重复派发。
- **子代理只写任务书指定的输出文件。** 被拒时把 `violations` 原样转回同一个子代理，你不替它改。
- **职责与范围每次写全。** 子代理先复述再动手，越界就停。格式见 `roles/_dispatch.md`。
- **口径先定后测。** 看到结果之后不改口径、容差、负载。要改就出契约的新版本，重采基线。
- **SE 审基线时能提的补测只限三类：** 基线的启动参数、环境变量、测试条件。写进契约的 `baseline` 和 `workload`，由人定。目标、SLA、负载口径不在这里改。
- **目标不因基线让步。** 基线达不到 SLA，不改 SLA、不改目标。工作点取单卡 QPS 最高的点，SLA 未达标记成基线状态；日常实验按相对改进和护栏判，SLA 只在终验卡。只有用户明确改目标，才升契约版本。
- **一次只对当前 champion 改一项。** 依赖另一项未进 champion 的采纳项的叠加改动，不进内环单独开试次；机制依赖某个上游前提（如 EP 已开、prof 能见对应通信）的候选，先核对前提，不成立就按机制不成立关闭并写清重开条件。
- **一轮的提案一个方向。** 一个 FO 每轮最多 2 个实验，必须同一个方向。引擎会退回方向不同的提交。
- **保留全部样本。** 不丢慢请求，不挑轮次。
- **凭据不落盘。** 对话里的密码、Token 只用于当前连接，不写进文件，也不发进对话房间。
- **基建归 Executor。** 建容器、开隧道、配 SSH、下数据、装依赖，一律派 Executor。你不上测试机，不直连远端。
- **子代理之间经对话服务器说话。** Reviewer 的提问由 FO 对话分身答，正在跑的 FO 不被打断。FO 请 Executor 往端口发请求也走房间。
- **引擎看不见的传输要记。** 用户答复、派发消息、子代理返回、叫停子代理，发生后就跑一条 `transmit`。
- **内环已停不等于机制被证伪。** 因“内环已停”或上游前提未满足而关闭的试次，下一轮不能当已证伪集用。
- **engine 不改。** 运行中发现引擎该改，记进交接文档，交用户决定。
- **skill 只经用户同意后修改。** skill 提案走引擎的 `proposal approve` 和 `release`。

## 项目目录

```text
<项目目录>/
├── contract.yaml      契约：目标、口径、边界、预算、停止条件、基线的启动参数和环境变量。批准后冻结
├── state.db           注册表：状态、评分、事件日志
├── STATE.md           引擎生成，不要手改
├── env.json           摸底记录
├── tasks/             任务书 k00N.json 和回执，tasks/out/ 是提案和排序的输出
├── trials/<t00N>/     每个试次：card.yaml、implement.yaml、progress.md、deploy.yaml、summary.yaml、
│                      verdict.yaml、track-<序号>.yaml、run/、prof/、hostprof/
├── dialog/<房间>.jsonl 对话服务器的记录，一个试次一个房间
├── final/             组合卡和终验的运行记录
├── experience/        项目经验：entries/xNNN-*.md 和引用明细 cites.jsonl
├── distill/           skill 提案
├── reports/           需求确认单、基线审批、SE整体分析_r<轮次>.md、各方向的分析报告、最终报告、交接文档
└── web/               引擎生成的离线页面，不手改
```

## 经验库

经验存 Markdown，一条一个文件，git 管版本。

| 位置 | 内容 | 谁写 |
|---|---|---|
| `<项目目录>/experience/entries/*.md` | 项目经验，`x` 开头 | FO 在实验总结里写，先是待审；SE 评估时判收不收。SE 评估时补的直接入库 |
| `experience/entries/*.md` | 跨项目共享经验，`L` 开头 | 外环 `proposal release` |
| `experience/proposals/*.md` | skill 提案 | Distiller 交、引擎回放后落盘 |
| `experience/releases.md` | 发布记录 | `proposal release` |
| `experience/skill_use.md` | 哪些项目用了哪一版 | `approve-contract` |

frontmatter 写编号、类型、状态、结论、证据、触发条件、作用域和统计；正文写细节。提案被拒或条目作废只改状态，不删文件，历史留在 git 里。

## 进度页

先 `python -I engine/cli.py web --project <项目目录>`，再后台起静态服务，根目录用项目目录：

```bash
python -I -m http.server <空闲端口> --bind 127.0.0.1 --directory <项目目录>
```

打开 `http://127.0.0.1:<端口>/web/index.html`。试次页第一屏是实验结果和 SE 的评估；内环页有实验总结表和每轮 SE 整体分析；交互链上引擎事件、对话消息、主会话的补记合在一起看。工作目录建好后，第一次回复用户就附上这个地址和离线路径 `<项目目录>/web/index.html`，不要等用户来问。之后每次停下都带。

## 对话服务器的 MCP 入口

子代理要读写对话房间，宿主里得登记 MCP 入口 `hongteng-dialog`。登记一次即可，改完重启宿主生效：

```json
{"mcp": {"servers": {"hongteng-dialog": {"command": "<python 的绝对路径>",
  "args": ["-I", "<skill目录>/engine/mcp_dialog.py"], "cwd": "<项目目录>", "env": {}}}}}
```

- 命令用主会话同一个 python 的解释器绝对路径。
- 子代理报告没有 `dialog_*` 工具：停下告诉用户入口没登记，附上这段配置的样子。
- 环境变量 `HONGTENG_DIALOG_POINTER` 可以把服务器地址指针换个位置，测试用。

## 什么时候读哪个文件

| 时机 | 读 |
|---|---|
| 现在就读 | `roles/operator.md`、`roles/overview.md` |
| 阶段 0 对齐 | `templates/待确认清单.md` |
| 派发任何任务之前 | `roles/_dispatch.md`，以及那个任务的角色文件 |
| 起草契约 | `templates/contract.yaml`、`templates/需求确认单.md` |
| 审基线 | `templates/基线审批.md`、`roles/engine/strategist.md` |
| 要知道有哪些 FO 方向、各管什么 | `roles/fo/registry.md` |
| 定口径、看数据是否有效 | `knowledge/measurement.md` |
| 采 prof、出 prof 报告 | `knowledge/profiling.md` |
| 要操作测试机 | `knowledge/remote-ops.md` |
| 要改代码 | `knowledge/code-mgmt.md` |
| 写实验卡的理论分析、做偏差归因 | `knowledge/theory-vs-practice.md` |
| 每轮开始前 | `knowledge/lessons.md` |
| 想知道引擎每步校验什么 | `engine/steps.py`，以及角色文件里的字段说明 |

## 旧流程

用户点名“用旧流程”时，按 `roles/legacy/六阶段流程.md` 走。那是文档驱动的六阶段流程，主会话担任项目角色，角色文件是 `roles/project.md`。默认不走它。

## 脚本

| 脚本 | 做什么 |
|---|---|
| `scripts/check_contract.py <项目目录>` | 只校验契约草稿，不批准，列出全部问题 |
| `scripts/prof_report/make_html.py <kernel_details.csv> -o report.html --profile <name>` | 生成“模型结构 × 执行序 × 算子耗时”的交互式树表 HTML。配套 `prof_csv.py`、`autodetect.py`、`breakdown.py`、`layer_order.py` |
| `scripts/new_exp.py`、`scripts/web.py` | 旧流程用的建目录和出页面脚本 |

纯标准库，用 `python -I` 运行，不需要装任何包。
