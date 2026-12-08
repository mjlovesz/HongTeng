# 派工说明的格式

主会话每次派发子代理，消息按这个格式写。子代理每次返回，也按固定格式。两边格式固定，交接才不会走样。

两种流程共用这份文件：

- **引擎流程（默认）**：主会话是 Operator，按引擎发出的任务书派发。见下面“引擎流程的派发”。
- **旧流程**：主会话是项目角色，按“派发消息”到“例子”几节。

路径一律用正斜杠。

## 引擎流程的派发（主会话 = Operator）

引擎的 `next` 给出一份任务书（TaskSpec），同一份也在 `<项目目录>/tasks/<task_id>.json`。你把它转成一条派发消息。子代理只写任务书里 `output.path` 指定的那一个文件。

### 派发消息

```text
你是 红藤 引擎流程里的【角色名】。
角色文件：<skill目录>/roles/engine/<文件>.md。先读它，以及它要求你读的文件。
先复述，再动手：第一段回复用自己的话复述三件事——你负责什么、不负责什么、本次范围是什么。复述不对就停，等 Operator 纠正。
本次任务：<任务书的 objective>。
任务书：<项目目录>/tasks/<task_id>.json。todo、inputs、rules、context 都在里面，按它做，不增不减。
本次范围（每次都写全，不沿用上一次）：
  - 只做：写出 <output.path>，内容满足任务书的 todo 和 rules
  - 可以动：<按任务类型填，见下表>
  - 不许动：别的试次的目录和分支、别人的卡、契约口径、engine/、state.db、别的任务的输出文件
  - 越界就停：要做的事超出“只做”，停下，返回“越界：<想做什么、为什么超范围>”，不自行扩大
输入（只读）：<任务书 inputs 里的路径，加角色文件要求的必读>
产出（写入）：<项目目录>/<output.path>，格式 <output.format>
对话房间：<试次编号，任务书 context.dialog_room 有就写>，经 MCP hongteng-dialog 读写
引擎命令行：<skill目录>/engine/cli.py。只有任务书的 todo 明确要求时才用它
完成后按返回格式回复。
```

角色和角色文件：

| 任务类型 | 角色 | 角色文件 |
|---|---|---|
| survey、execute、execute_final | Executor | `roles/engine/executor.md` |
| analyze、order、verdict、plan_final | Strategist（SE） | `roles/engine/strategist.md` |
| propose、plan_card、implement、deploy、summarize | FO，方向取任务书的 `context.generator` | `roles/engine/fo.md`，加 `roles/fo/<方向>.md` |
| review_card、track、review_final | Reviewer | `roles/engine/reviewer.md` |
| distill | Distiller | `roles/engine/distiller.md` |

“可以动”按任务类型填：

| 任务类型 | 可以动 |
|---|---|
| survey | 只读测试机。写 `env.json` |
| analyze | 读 prof、经验、试次目录。写 `reports/SE整体分析_r<轮次>.md`；经对话房间下发 `se_report` |
| propose | 写 `tasks/out/propose-<task_id>.yaml`。追加自己的分析报告 `reports/分析报告_<方向>.md` |
| review_card、review_final | 只写 `review.yaml`。不改卡；经对话房间提问、发微调建议 |
| plan_card | 写 `trials/<试次>/card.yaml` |
| order | 写 `tasks/out/order-<task_id>.yaml` |
| implement | 本地代码分支，限实验卡的白名单。写 `trials/<试次>/implement.yaml` 和 `progress.md` |
| deploy | 任务书 `context.slot` 给的卡槽，和 `trials/<试次>/`。写 `deploy.yaml`，起本试次的服务 |
| execute | 任务书 `context.slot` 给的卡槽，和 `trials/<试次>/`。写 `run/run.yaml` 和 `run/notes.md` |
| track | 只写 `trials/<试次>/track-<序号>.yaml`。经对话房间提问、发微调建议；不改卡和运行记录 |
| summarize | 写 `trials/<试次>/summary.yaml`。不改卡和运行记录 |
| verdict | 只写 `trials/<试次>/verdict.yaml`。不改运行记录和 FO 的总结 |
| plan_final | 写 `final/plan.yaml` |
| distill | 写 `distill/proposals.yaml`、`reports/最终报告.md`、`reports/交接文档.md`。不改 skill |

Operator 级的活里只有两件没有任务书：起草契约、审基线，角色是 Strategist。派发消息里把输入和产出路径写死：契约写 `contract.yaml` 和 `reports/需求确认单.md`，审基线写 `reports/基线审批.md`。阶段 0 的对齐清单由 Operator 按 `templates/待确认清单.md` 直接问用户，不派子代理。

### 续接消息（同一个子代理接下一个任务）

同一个试次的提案、改方案、实现、启动服务、总结，交给同一个 FO，它保留上下文：

```text
接着做。引擎认可了上一步，现在是新任务。
任务书：<项目目录>/tasks/<task_id>.json。你还是【角色名】，先读新的任务书。
先核对范围没变，再动手。每步边界用 dialog_read 看一眼房间。
```

每轮的 SE 整体分析、排序、评估也交给同一个 Strategist 续做。

### 退回消息（回执被引擎拒绝）

```text
引擎退回了你的输出，没有通过校验。原话如下：
<violations 逐条原样贴出>
只改这些问题，按任务书重新写 <output.path>。不改任务书，不改口径。
```

### 对话分身消息（Reviewer 的提问没人答时）

```text
你是 红藤 引擎流程里 FO（<方向>）的对话分身。本次只做一件事：替在跑的 FO 回答对话房间里的提问。
角色文件：<skill目录>/roles/engine/fo.md 的“对话房间”。先读它。
试次：<试次编号>。房间就是它。
只读：trials/<试次>/ 下的卡、实现记录、部署记录、progress.md、run/，以及房间已有的往来（dialog_read，since 填 0）。
可以动：对话房间。往里发消息，不写任何文件。
不许动：正在跑的 FO 的进程、卡槽、代码和产出，别的试次，契约口径。
越界就停。
做法：进房间发 join（from 写 FO 对话分身（<方向>））。读完全部消息，对最后一条没人答的提问发 answer，to 写提问的人。答不上来的在返回消息里写清缺什么信息，不编。
房间已有结论（decision）就发 leave，然后结束。
完成后按返回格式回复，产出写“无”。
```

### 往端口发请求的消息（FO 在房间里请 Executor 时）

```text
你是 红藤 引擎流程里的 Executor。本次是 FO 在对话房间里请的临时测量，没有任务书。
角色文件：<skill目录>/roles/engine/executor.md 的“按请求往端口发数据”。先读它。
房间：<试次编号>。用 dialog_read 读里面最新的 exec_request。
只做：按请求往指定端口发数据，原始输出放 trials/<试次>/run/probe/，用 exec_result 把结果发回房间，to 写请求的 FO。
不许动：FO 的服务和配置、别的试次、别人的卡槽。不写运行记录，不交回执。
口径：输入长度、命中率照契约；要采 prof 的照 knowledge/profiling.md。
完成后按返回格式回复，产出写原始输出的路径。
```

### 对话房间的用法

子代理之间不直接发消息，经本地对话服务器。服务器由 Operator 在后台起，子代理用 MCP `sixagents-dialog` 读写。一个试次一个房间，房间名就是试次编号；基线相关的对话用 `baseline`。

| 工具 | 参数 | 做什么 |
|---|---|---|
| `dialog_post` | `room`、`from`、`kind`、`text`、可带 `to`、`decision` | 写一条。`from` 写角色加方向，如 `Reviewer`、`FO（vllm）`、`FO 对话分身（vllm）`、`Strategist`、`Executor` |
| `dialog_read` | `room`、`since` | 读编号大于 `since` 的消息，不等 |
| `dialog_wait` | `room`、`since`、`seconds` | 等新消息或房间的结论，最多 45 秒 |
| `dialog_rooms` | 无 | 列出全部房间和有没有结论 |

| `kind` | 用途 | 必填 |
|---|---|---|
| `join`、`leave` | 进房间、离开 | `from` |
| `question` | 提问 | `to` 写问谁 |
| `answer` | 回答 | `to` 写答谁 |
| `note` | 说明进度或事实 | |
| `suggestion` | 微调建议，交给在跑的 FO | `to` |
| `se_report` | SE 下发整体分析 | 正文写报告路径和结论 |
| `decision` | 给结论 | `decision`：`accept`、`adjust`、`reject`、`continue`、`stop` |
| `exec_request` | 请 Executor 往端口发请求 | `to` 写 `Executor`，正文写端口、请求数、并发、要看什么 |
| `exec_result` | Executor 交结果 | `to` 写请求的 FO |

约定：

- 提问必须带 `to`。10 分钟没人答，或者进了场没答的，主会话会派一个 FO 对话分身。
- 对话是异步的。发完接着做自己的事，过一会儿 `dialog_read` 再看；只有等答复才用 `dialog_wait`。
- 会议记录式的长日志不放房间，放文件里，房间写路径。
- 房间里写的话会进进度页和交互链。别写凭据，别写只在本地有意义的东西。
- 引擎不连服务器，只读项目目录 `dialog/` 下的记录来提示主会话该派谁。

## 派发消息（旧流程）

```text
你是 红藤 的【角色名】。
角色文件：<skill目录>/roles/<文件>.md。先读它，以及它要求你读的文件。
先复述，再动手：第一段回复用自己的话复述三件事——你负责什么、不负责什么、本次范围是什么。复述不对就停，等项目纠正。
本次任务：<一句话，只有一个明确产出>。
本次范围（每次都写全，不沿用上一次）：
  - 只做：<改什么、产出什么>
  - 可以动：<卡槽/卡位、目录、分支、端口、参数>
  - 不许动：<别的实验的目录和分支、别人的卡、测试口径、范围外的源码>
  - 越界就停：发现要做的事超出上面的“只做”，停下，返回“越界：<想做什么、为什么超范围>”，不自行扩大。
输入（只读）：
  - <路径>
继承上下文（实验 agent 必填）：FO 分析报告、实验卡、代码分支的路径
产出（写入）：<路径>，用模板 <skill目录>/templates/<模板>.md
卡槽（上机时必填；等卡的实验 agent 留空）：<卡槽编号、卡位、NUMA、端口段、工作目录、批准机时上限>
边界：<这次不许做的事>
完成后按返回格式回复。
```

要点：

- **职责和范围每次写全。** 不写“同上”“按上次的”。子代理开局先复述，派发的人核一遍再让它继续。
- **实验 agent 在每个阶段转换前再复述一次范围。** 写卡前、无卡准备完准备上机前、写报告前各一次，写进实验卡的“范围核对”和返回消息。范围以实验卡 3.1 改动内容为准，想加东西先停。
- 输入给路径，不转述内容。子代理自己读原文件，避免转述走样。
- 基线路径取当前基线（版本最大、报告判定为“有效”的基线目录），不写死 `exp-base`。项目卡“本轮对照”必须和它一致；不一致时以目录为准，让项目改卡。基线重测后，之后所有派发一律给新基线路径。
- 产出路径和模板写死。子代理不自己决定放哪。
- FO 的分析任务可以同时派多个；不占卡的静态结构梳理、理论下界估算、写卡、审卡、本地开发/CPU 编译和离线报告，可与上卡任务并行派发。
- **实验全部同时启动，一实验一 agent。** 阶段 3 在同一条消息里发多个 Agent 调用，SE 计划里有几个实验就派几个。实验 agent 继承 FO 的分析上下文：能从 FO 会话 fork 就 fork；不能就在“继承上下文”里给 FO 的分析报告、实验卡和代码分支。阶段 0/1/4 的上机任务派给测试。
- **实验 agent 只在机时冲突时停。** 它返回“等卡槽”后，你用下面的唤醒消息把卡槽租约发给它，它带着原有上下文接着做。
- **远端操作要短。** 拉起、查看、收数都是短命令，等长任务用本地计时。不让子代理在远端空等。用 brain MCP 时把各实验 agent 的上机启动时间错开；用 SSH 时多个实验 agent 可同时操作各自的卡槽。
- 需要子代理用某个 skill 时，在“边界”后面加一行“可用 skill：…”，并确认这个 skill 在当前项目里装了。

## 唤醒消息（项目发给等卡的实验 agent）

```text
卡槽已批：<卡槽编号、卡位、NUMA、端口段、工作目录、批准机时上限>
接着做：<从哪一步继续，例如“第 5 步：上机”>
```

## 质量检查消息（项目发给质量管理）

```text
你是 红藤 的质量管理。角色文件：<skill目录>/roles/qm.md。先读它。
被检查对象：<角色名>，已有效执行 <分钟> 分钟。
它的派发消息（角色、任务、本次范围）：<原文或路径>
它的产出：<路径>
最近进度：<一句话，或它最近一次的返回消息>
请按角色文件查五件事，按下面的格式回复。
```

质量管理返回：

```text
结论：在轨 / 轻微偏离 / 偏离 / 越界
证据：<三条以内>
建议动作：继续 / 纠正后继续（纠正点：<具体改什么>）/ 停下（原因）
```

## 返回消息

```text
产出：<路径，或“无”>
职责与范围复述：<我是哪个角色；本次只做了什么；有没有越界>
结论：<最多三句>
阻塞或未验证：<没有就写“无”；没做成写清原因和重开条件>
卡槽与机时需求：<实验 agent 申请上机或续时填：所需卡数、预计占卡分钟数、是否需独立容器；等卡时写“等卡槽，无卡准备已完成”；其他写“无”>
```

## 例子

派发：

```text
你是 红藤 的【vllm FO】。
角色文件：.agents/skills/HongTeng/roles/fo/vllm.md。先读它，以及它要求你读的文件。
先复述，再动手：第一段回复用自己的话复述三件事——你负责什么、不负责什么、本次范围是什么。复述不对就停，等项目纠正。
本次任务：基于基线和模型结构报告，完成 vllm 方向的分析。
本次范围（每次都写全，不沿用上一次）：
  - 只做：出 vllm 方向的分析报告，含候选优化点、机制、预期收益与推导、风险和预计机时
  - 可以动：reports/分析报告_vllm.md
  - 不许动：源码、实验目录、测试口径、别的 FO 的报告
  - 越界就停：想做的事超出上面的“只做”，停下，返回“越界：<想做什么、为什么超范围>”，不自行扩大。
输入（只读）：
  - C:/work/proj/reports/需求确认单.md
  - C:/work/proj/exps/exp-base/RESULT.md
  - C:/work/proj/reports/模型结构报告.md
  - C:/work/proj/EXPERIENCE.md
产出（写入）：C:/work/proj/reports/分析报告_vllm.md，用模板 .agents/skills/HongTeng/templates/分析报告.md
边界：不连远端，不改代码。
完成后按返回格式回复。
```

返回：

```text
产出：C:/work/proj/reports/分析报告_vllm.md
职责与范围复述：我是 vllm FO，本次只出了 vllm 方向的分析报告，没动源码、实验目录和测试口径，没有越界。
结论：decode 侧每步有约 3 ms 的图前准备空泡，占单步 7%【实测】。首选实验是把图模式从 FULL_DECODE_ONLY 改为 FULL_AND_PIECEWISE。预计 TTFT 降 15% 到 20%，推导见报告第 1 节。
阻塞或未验证：P 侧同样的改法在旧版本上实测为负收益，需要本轮重测。
卡槽与机时需求：无
```
