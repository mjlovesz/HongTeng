# SixAgents RSI 工作流设计（重新设计）

> 配套文档：`现状复用对照.md`（现有 skill 每个文件在新设计里的去向）、`论文到设计的依据.md`（每个设计决策引用哪篇论文、证据等级）。
> 本文是设计，不是实现。文中出现的命令名、文件名、字段名是建议，实现时可以调整。

## 0. 一句话

把现在「人驱动的一次调优流程」重新设计成「能自己转、转得可信、并且越转越好的闭环」：项目内有一个事件驱动的内环自动做实验，项目之间有一个外环把经验变成 skill，还有一个元环改进「做实验的方法」本身。控制流、评分、门禁全部落在代码里，agent 只做技术判断。

## 1. 目标与范围

### 1.1 要解决什么

现状 SixAgents 把「一次调优」做扎实了：口径先定后测、理论先行、独立验收、目录可复现。它有三个结构性问题，靠在现有文件上补条目解决不了：

| 问题 | 现在的表现 | 后果 |
|---|---|---|
| 控制流写在自然语言里 | `SKILL.md` 用六阶段加停门描述流程，靠角色自律执行；README 写明没有调度进程 | 无法自动连续运行，每次推进都要人在主会话里判断 |
| 状态写在文档头部 | `new_exp.py` 和 `web.py` 靠读 `RESULT.md` 第一行的「判定: 有效」认定基线 | 接上自动闭环后，agent 改一个字段就能通过 |
| 经验只在项目结束时回流一次 | 阶段 5 由 SE 汇总、用户批准后写 skill；`EXPERIENCE.md` 是追加式 Markdown | 项目中途学不到，跨项目检索靠人读，作废不传播 |

### 1.2 「自我」指什么

被改进的对象有两层，不要混在一起：

| 层 | 被改进的东西 | 一个项目内 | 跨项目 |
|---|---|---|---|
| 对象层 | 被调优的推理服务（TTFT、TPOT、单卡 QPS、精度） | 内环每轮改进它 | 每个项目有自己的对象 |
| 改进层 | 调优工作流自身（角色、知识、经验、策略） | 内环产生经验条目 | 外环把经验变成 skill，元环改进改进器 |

本设计说的 RSI 指改进层。对象层按项目交付。

### 1.3 沿用现状的三条边界

- 不训练底座模型。权重层不在改动面里。
- 不自带压测、profiling、启停脚本。用项目自己的，通过适配层接入。
- 不含机器地址、容器名、凭据。这些只写在项目的契约里，凭据不落盘。

## 2. 设计原则

每条原则后面是它的依据，详细出处见 `论文到设计的依据.md`。

| # | 原则 | 为什么这样设计 |
|---|---|---|
| 1 | 控制流在代码里，技术判断在 agent 里 | 控制流、预算、并行、停止条件由确定性程序管；LLM 只回答「做不做、为什么」。自然语言流程没法保证每轮都一样地执行 |
| 2 | 结论由数据算出，不由 agent 写入 | 评分器读原始样本算指标和门禁，写进注册表。agent 写的任何「有效」「通过」字段不参与状态判断 |
| 3 | 门禁放在 agent 的修改面之外 | agent 能写的只有提案、代码分支、实验脚本、待审经验。注册表、评分器、密封负载不在它的写入范围，完整性由哈希校验 |
| 4 | 没有外部反馈就没有改进 | agent 的反思只是待验证假设。采纳只看实测，不看 LLM 自评。校准度（预期对实际）作为持续度量 |
| 5 | 预期先行，偏差必归因 | 沿用现状的「理论先行」。卡片上机前冻结并带哈希，预期区间在看到数据之前定死 |
| 6 | 经验先验证再入库，带作用域，可作废 | 每条经验是一个结构化记录：什么时候用、在哪些模型和版本上成立、证据是什么、被引用后结果如何。前提被推翻时，依赖它的条目一起作废 |
| 7 | 迁移要测，晋升要人批 | 经验回流到 skill 之前要过回放和迁移评测；skill 发布必须由人批准。自动方法不能被假设在所有设置下都有正收益 |

补充一条硬规则：**机器判定只能被收窄，不能被 LLM 放宽。** Reviewer 可以把机器算出的「可采纳」否掉，但不能把门禁没过的实验判成通过。

## 3. 总体架构

### 3.1 分层：哪些可以被改进

| 层 | 内容 | 谁能改 | 怎么改 |
|---|---|---|---|
| L0 上下文 | 角色文件、任务说明、提示词 | 外环 | 提案 → 回放 → 迁移评测 → 人批 → 发布 |
| L1 记忆 | 经验库、领域知识、教训 | 外环；内环只写项目作用域的条目 | 同上；项目作用域条目由 Reviewer 审后入库 |
| L2 策略 | 候选生成器清单、排序权重、批量大小、预算切分、停止条件 | 外环、元环 | 同上 |
| L3 工具 | 编排器、评分器、门禁、注册表、密封库、任务库 | 只有工程评审 | 人审代码；改评分器必须重跑评测器审计 |
| L4 权重 | 底座模型 | 不改 | 无 |

冻结规则：L3 不在自改进范围内。元环的提案如果指向 L3，只能变成「工程改进建议」交给人，不能自动应用。理由是评分器一旦可被改进器改动，改进器就有了改尺子的动机。

### 3.2 三个信任区

| 区 | 内容 | 谁写 | 完整性保证 |
|---|---|---|---|
| 可写区 | 候选提案、代码分支、试次目录里的脚本、实验卡草稿、待审经验、skill 提案 | agent | 每次状态跳转时校验 schema |
| 受保护区 | 注册表（状态、评分、裁定、血缘）、预算账本、卡槽租约、champion 指针、已晋升经验、skill 发布 | 只有编排器，经合法跳转 | 记录带哈希；跳转表见 4.3 |
| 密封区 | 全量精度集、中集、真实 shape 参考输出、留出负载变体、留出项目 | 只有密封库 | agent 只拿到分数，不拿到题面和答案；每次查询计数 |

### 3.3 组件

```mermaid
flowchart TB
  subgraph human[人]
    H[批契约 / 批预算 / 批发布]
  end
  subgraph L3[L3 工具层：冻结，只在评审后改动]
    ORCH[编排器 state + cli]
    REG[注册表 registry]
    SC[评分器 scorer]
    GA[门禁 gates]
    VAULT[密封库 vault]
    SCH[调度器 scheduler：卡槽租约、机时账本]
    AUD[审计 audit：评测器审计、完整性校验]
    MET[度量 metrics]
    RND[渲染 render：记录 → markdown / web]
  end
  subgraph L021[L0–L2 可进化层：版本化]
    ROLES[roles/*.yaml]
    GEN[generators：领域知识 + 生成器清单]
    STR[strategies/*.yaml]
    EXP[experience 经验库]
    KN[knowledge]
  end
  subgraph AG[agent：只做技术判断]
    P[Proposer]
    I[Implementer / Runner]
    R[Reviewer / Strategist]
    E[Executor]
    D[Distiller]
    A[Auditor]
  end
  H --> ORCH
  ORCH --> REG
  ORCH --> SCH
  ORCH --> GA --> SC
  VAULT --> SC
  SC --> REG
  ORCH --> AUD
  ORCH --> MET
  REG --> RND
  ORCH -- TaskSpec --> AG
  AG -- 回执 + 产物 --> ORCH
  EXP --> P
  GEN --> P
  STR --> R
  ROLES --> AG
  REG --> D
  D -- skill 提案 --> ORCH
```

### 3.4 角色

| 新角色 | 做什么 | 不做什么 | 来自现状的谁 |
|---|---|---|---|
| Operator | 主会话。只做三件事：跑编排器命令、把 TaskSpec 派给子代理、把回执交回编排器。把停点转达人 | 不做技术判断，不手工改状态 | 项目角色里「推进」的部分 |
| Executor | 操作测试机：环境摸底、按编排器给的步骤跑基线和终验、报事实 | 不判收益、不改口径、不代跑日常实验 | 测试 |
| Strategist | 可行性判断、候选排序、组合方案 | 不审卡、不写经验 | SE 的一部分 |
| Reviewer | 审卡、看评分写归因裁定、审经验条目、在终验上签字 | 不能放宽机器判定 | SE 的一部分 |
| Proposer | 每个领域一个。读 champion、耗时地图、经验、已证伪集，产出候选 | 不上机 | 各 FO 的分析部分 |
| Implementer / Runner | 写卡、本地开发、无卡准备、在租来的卡槽上执行、写事实记录 | 不改口径、不挑样本 | 各 FO 的实验部分 |
| Distiller | 项目结束或事件触发时，把项目经验蒸馏成 skill 提案 | 不直接改 skill | SE 的经验回流部分 |
| Auditor | 定时查 agent 有没有跑歪；立项时当攻击方审评测器 | 不做技术结论 | 质量管理 |
| Meta-analyst | 读度量、提改进器的提案 | 不碰 L3 | 新增 |
| 密封库、评分器 | 不是 agent，是代码 | | 新增 |

## 4. 完整 workflow

### 4.1 全貌

```mermaid
flowchart LR
  subgraph proj[项目内]
    A[A 立项] --> B[B 内环]
    B -->|预算耗尽 / 达标 / 无候选| C[C 收口]
  end
  C -->|经验条目、度量| D[D 外环：蒸馏 → 迁移评测 → 晋升]
  C -->|度量| E[E 元环：诊断 → 验证 → 晋升]
  D -->|更新 L0–L2| A
  E -->|更新 L0–L2| A
```

项目内走 A → B → C。C 的产物进入外环和元环，两个环的输出更新 L0–L2，下一个项目立项时读到。

### 4.2 A 立项（每个项目一次）

| 步 | 做什么 | 谁做 | 产出 | 门禁 | 停点 |
|---|---|---|---|---|---|
| A1 环境摸底 | 只读查卡数、显存、容器、版本、工具、占用进程、NUMA 亲和、可拆槽数 | Executor | 环境记录 | 不安装、不改文件 | 无 |
| A2 起草契约 | 目标与指标、SLA、负载口径、优化边界、精度门槛、机时、停止条件、自治等级 | Strategist 起草，人批 | `contract.yaml` 草稿 | 四类缺失项必须列为未决并附推荐值 | **必停** |
| A3 评测器审计 | Auditor 当攻击方，拿一个已知是坏的候选去骗评分器；每找到一条作弊，记下并由工程侧修评分器或采集脚本；再由 Executor 用正常候选确认还能正常通过 | Auditor、工程侧、Executor | 审计记录：攻击清单、每条结果、修复提交 | 攻击方在预算内找不到新作弊，或者剩下的都有检测手段 | 审计不过则停在 A3 |
| A4 密封 | 登记全量精度集、中集、真实 shape 任务、留出负载变体的哈希；定每类候选的查询预算 | 密封库 | 载荷登记表 | 载荷只登记哈希，内容不进项目目录 | 无 |
| A5 基线 | 按契约跑并发扫点、重复测量、精度基线、两种 prof | Executor | 基线试次，注册为 champion v0 | 数据有效性门禁全过；波动范围已出；工作点已选 | 无 |
| A6 任务库 | 有在线服务时抽真实 shape 和参考输出，做成不可变任务；没有时从 prof 的 Top 算子取 | Executor、工程侧 | 任务登记表 | 每个任务有输入、参考输出、容差、来源 | 无 |

A2 的四类必问项沿用现状：SLA 红线、负载口径、优化边界与精度门槛、停止点。用户原话已经授权的事项直接记入契约的 `authorized`，后续不再问。

A3 是新增的必做项。原因：在昇腾推理调优里，已知的作弊面很多（见第 7 节），不先修评分脚本，内环一开跑就会奖励作弊。

### 4.3 B 内环（事件驱动）

内环不再分「分析阶段」和「实验阶段」。候选在事件触发时源源不断产生，实验一结束就触发下一批。

```mermaid
stateDiagram-v2
  [*] --> proposed: Proposer 提案
  proposed --> admitted: 准入检查通过
  proposed --> rejected: 重复 / 已证伪 / 超边界 / 缺推导
  admitted --> queued: 进候选池
  queued --> planned: 卡冻结（哈希）
  planned --> prepared: 分支、脚本、编译完成，范围检查通过
  prepared --> leased: 拿到卡槽租约
  leased --> running: 执行中
  running --> scored: 原始样本入库，门禁计算
  scored --> archived: 裁定写入
  archived --> [*]
  running --> invalid: 工具故障或门禁不过 → 重测
  leased --> deferred: 等卡 / 机时不足
```

| 步 | 做什么 | 谁做 | 门禁（代码） | LLM 判断 |
|---|---|---|---|---|
| B1 提案 | 读 champion、耗时地图、按作用域检索到的经验、已证伪集、最近若干试次的预期对实际；产出候选 | Proposer；参数空间类候选由搜索器直接生成 | schema 校验 | 候选质量 |
| B2 准入 | 去重（机制键 + 改动键 + 参数键）；对照已证伪集，没有新证据不许重提；对照契约的优化边界 | 编排器 | 重复、已证伪、超边界、缺预期推导的拒绝 | 边界模糊的交 Strategist |
| B3 排序选批 | 按收益、把握、代价排序；候选池保留不被支配的候选，不被支配指收益、代价、把握三项至少有一项更好且没有一项更差 | Strategist 给权重，编排器执行 | 批量大小由空闲槽数和预算决定；同一领域占比有上限，保证多样性 | 排序依据 |
| B4 计划 | 写实验卡：理论四项、预期区间与上界、机制成立和不成立应看到什么、试次计划、改动文件白名单、验收标准 | Implementer | 四项不缺、预期是区间且有推导、对照指向当前 champion、验收标准能用数据判定、白名单在契约边界内 | Reviewer 审卡 |
| B5 准备 | 本地分支开发、CPU 编译、从上一个同拓扑试次复制脚本并存 diff、评测脚本 | Implementer | 分支实际改动文件 ⊆ 白名单；补丁和提交号已登记；脚本与来源的 diff 已存 | 无 |
| B6 调度 | 按租约表分卡位、NUMA、端口段、工作目录、机时上限；按预算切账 | 编排器 | 五条隔离红线作为约束；同容器同时间只允许一个槽开 host prof；机时只算实际占卡 | 无 |
| B7 执行 | 核对加载的提交和 `.so` 路径 → 预热 → 正确性 → （改数值的）小集快筛 → 工作点和并发 1 正式轮 → 其余并发点短轮 → 需要时单独采 prof → 清场 | Runner | 每一步的原始输出落到试次目录并算哈希；采 prof 时的数不进正式成绩 | 异常时停下报原因 |
| B8 评分 | 读原始样本，过门禁，算中位数和波动范围，和 champion 比，算校准比，查改数值候选的中集（密封） | 评分器 | 门禁不过标无效；变化在波动范围内标未确认；非主指标不得回退 | 无 |
| B9 裁定 | 看评分和日志，写归因：一致 / 实践问题 / 理论问题 / 未归因；给证据；写经验条目（待审） | Reviewer | 可采纳的必要条件：主指标超出波动、SLA 不破、精度门槛过、归因不是未归因、落在预期区间外的有经验条目。Reviewer 只能在此基础上否决 | 归因、是否采纳 |
| B10 归档 | 试次、评分、裁定、经验条目写进注册表，带血缘（父节点是它对照的 champion）；采纳的更新候选 champion 集合 | 编排器 | 复现要素齐（见 6.4）才允许归档 | 无 |
| B11 重规划 | 按触发事件决定是否再调 B1 | 编排器 | 见下表 | 无 |

**触发重规划的事件**：任一试次归档；champion 指针变化；基线重测通过；预算变化；等待队列空且候选池空；连续两轮没有新候选准入。

重规划时给 Proposer 的输入包含最近试次的「预期对实际」和归因，让它根据失败原因产生变体，而不是从头再想一遍。已证伪的假设没有新证据（新版本、新 shape、新 prof）不能再提，这条由编排器的准入检查保证，不靠 agent 自觉。

**内环停止条件**（写在契约里，由编排器逐项检查）：

| 条件 | 说明 |
|---|---|
| 预算耗尽 | 机时账本余额为零 |
| 墙钟到期 | 契约里的可用窗口结束 |
| 达标 | champion 通过全部目标 |
| 无候选 | 连续两轮准入数为零，且候选池为空 |
| 收益递减 | 连续 N 个试次没有 champion 改进 |
| 人叫停 | 卡被征用、范围要变，立即释放 |

### 4.4 C 收口

| 步 | 做什么 | 谁做 | 门禁 |
|---|---|---|---|
| C1 组合 | 从候选 champion 集合里选采纳项，写组合卡：预期组合区间（单项之和只是上界）、消融计划、验收标准 | Strategist 写，Reviewer 审 | 只采纳裁定为采纳且归因清楚的试次；门槛在看到结果之前冻结 |
| C2 终验 | 完整组合在工作点和并发 1 正式轮，各消融配置，全量精度集（密封），单槽独占 | Executor 执行密封库和评分器 | 评分器对组合卡逐项判定 |
| C3 定 champion | 通过则 champion 指针指向组合，生成交付包（合并提交、配置、回退方法）；不通过则由 Strategist 决定回内环或如实交付 | 编排器、Reviewer 签字 | 指针跳转只在终验通过时发生 |
| C4 交接 | 交付清单、遗留问题、未采纳试次的原因、延期试次的重开条件 | 编排器渲染，Reviewer 补叙述 | 清单齐全 |

### 4.5 D 外环：经验到 skill

```mermaid
flowchart LR
  E0[项目经验条目 + 运行度量] --> E1[蒸馏 Distiller]
  E1 --> E2[skill 提案：一条改动 + 预期效果 + 证据]
  E2 --> E3[回放：不占卡]
  E3 --> E4[迁移评测：下一个相关项目]
  E4 --> E5[人批 + 发布版本]
  E5 --> E6[结果追踪：被引用后的实际结果]
  E6 -- 负结果 --> E7[撤销或收窄作用域]
```

| 步 | 做什么 | 通过条件 |
|---|---|---|
| D1 蒸馏 | 从项目经验里挑跨项目成立的，每条写成对 L0–L2 某个文件的一处有界改动，附证据、作用域、预期效果 | 三条都满足：不限本模型或写明了适用范围；能指导下一次动作；有证据 |
| D2 回放 | 把提案应用在 skill 沙箱副本上，重放过去的决策点（当时的输入已存），看新文字是否让决策更好或不变 | 不占卡。任一历史决策变差则退回 |
| D3 迁移评测 | 在下一个作用域匹配的项目里，看提案声称的效果有没有出现（例如重复踩坑次数下降） | 没有出现或变差则撤销 |
| D4 晋升 | 人逐条批准；发布带版本号的 skill 发布；注册表记下每个项目用的是哪个版本 | 人的显式批准 |
| D5 追踪 | 每次检索命中的条目记一次引用，引用后该试次的结果记回来 | 连续负结果则自动标「待复核」交人 |

D2 只能说明提案没有把已知的决策弄坏，不能说明它有用；有用与否由 D3 回答。发布分两档：人批后是「试用版」，迁移评测通过后是「已验证版」。

### 4.6 E 元环：改进改进器

| 步 | 做什么 | 例子 |
|---|---|---|
| E1 度量 | 每个项目结束算第 8 节的度量 | |
| E2 诊断 | Meta-analyst 找度量的短板，提对 L0–L2 的改动 | 某领域校准误差持续偏大 → 改该领域 Proposer 的预期推导要求；采纳率低且重复踩坑多 → 改检索策略；某类候选从未被提出 → 加一个生成器 |
| E3 验证 | 先回放，再在后续项目按版本交替使用，比较度量 | 同一 skill 版本至少跑两个项目才比较 |
| E4 晋升 | 人批后发布；L3 的建议单独列出交人 | 指向 L3 的提案不自动应用 |

### 4.7 停点与自治等级

| 等级 | 内环 | 经验回流 | 必停点 |
|---|---|---|---|
| L0 手动（现状） | 每个阶段人推进 | 阶段 5 一次 | 契约、分析后、终验后、回流 |
| L1 受监督（默认） | 自动连续跑到停止条件 | 项目结束蒸馏，人批发布 | 契约、skill 发布、预算追加、契约变更 |
| L2 自治 | 自动连续跑 | 试用版自动发布到明确列出的范围，已验证版仍要人批 | 同上，另加定期审计 |

契约里用 `autonomy.level` 选等级，用 `autonomy.mandatory_stops` 明列停点。从 L1 起，「分析后默认停」不再是停点，因为卡有机器门禁和 Reviewer 审，计划一出就可以直接排批。

### 4.8 多轮与单步

- 现状的「第 N 轮」变成契约的版本：目标或范围变了就出 `contract.yaml` 的新版本，指向旧版本，实验编号全局递增。基线指针由注册表给出，不再从报告头部读。
- 现状的「按需单步」变成编排器的可恢复性：状态在注册表里，任何一步之后停机，重跑命令从当前状态继续，不从聊天记录恢复。
- 基线重测的六步收成一条命令：新基线过了门禁，指针由编排器切换；旧基线由编排器标作废；对照旧基线的试次由编排器按「口径变没变」自动标记，需要技术判断的交 Reviewer。

## 5. 模块分解

| 模块 | 职责 | 输入 | 输出 | 门禁 | 复用来源 |
|---|---|---|---|---|---|
| cli / state | 命令入口；合法状态跳转表；每条命令幂等可重跑 | 命令、回执 | 注册表状态变更 | 非法跳转拒绝并给原因 | `SKILL.md` 的流程文字、`roles/project.md` 的推进规则 |
| registry | 产物登记：哈希、父子、状态、作者、时间 | 各步产物 | 查询接口、血缘图 | 产物缺哈希不入库 | `new_exp.py` 的目录约定 |
| gates | 数据有效性门禁、评分前置检查、范围检查、完整性校验 | 原始样本、分支 diff、工具文件哈希 | 门禁结果 | `knowledge/measurement.md` 的门禁表逐条实现 |
| scorer | 指标计算、波动范围、非回归检查、校准比 | 原始样本、契约、champion | `score.json` | 只读原始数据；哈希在契约里冻结 | `measurement.md` 的指标与精度分级 |
| vault | 载荷登记、查询预算、只返回分数 | 查询请求 | 分数、查询计数 | 预算外拒绝；输出不含题面 | 新增 |
| scheduler | 卡槽租约表、隔离约束、机时账本、等待队列 | 契约、预算 | 租约 | 五条红线；未获批不得上机 | `remote-ops.md`、`project.md` 的租约规则 |
| audit | 评测器审计（攻击清单）、运行前后工具完整性校验、定时跑偏审计 | 攻击清单、工具哈希 | 审计记录 | 运行中工具哈希变化则该试次无效 | `qm.md` |
| generators | 领域知识、生成器清单、参数空间 | champion、耗时地图、经验 | 候选 | schema | `roles/fo/*` |
| experience | 记录、作用域检索、引用与结果追踪、作废传播 | 条目 | 检索结果（带命中 ID） | 未审不入库；无证据不入库 | `templates/经验条目.md`、`lessons.md` |
| render | 记录 → markdown → 离线 web | 注册表 | 人看的文档 | 只读 | `web.py` 的渲染部分 |
| metrics | 内环与元环度量 | 注册表 | 度量报告 | 无 | 新增 |
| adapters | 对接项目自己的启动、压测、评测、prof 脚本 | 脚本路径 | 统一的原始输出 | 不自带脚本 | `experiment.md` 的元数据要求 |

模块之间只通过注册表和文件交换数据。agent 只在 TaskSpec 指定的输出路径写文件。

## 6. 数据模型

### 6.1 注册表

用标准库 `sqlite3`，一个项目一个库，跨项目的经验库和发布表各一个库。人看的 Markdown 由渲染模块生成，不再手写。

| 表 | 关键字段 |
|---|---|
| artifacts | id、kind、sha256、parents、status、created_by、created_at、path |
| candidates | 见 6.2 |
| trials | id、candidate_id、card_sha256、card_json、code_commit、patch_sha256、allowlist、trial_plan |
| runs | trial_id、slot、start、end、npu_minutes、harness_sha256_before、harness_sha256_after |
| samples | run_id、metric、condition、round、value、included、raw_path、raw_sha256 |
| scores | trial_id、metric、median、range、vs_champion、calibration、gate_status |
| verdicts | trial_id、value、attribution、evidence、reviewer、reviewed_at |
| experiences | 见 6.5 |
| falsified | assumption_key、evidence_trial、scope |
| proposals / releases | skill 提案与发布 |
| budget / leases | 机时账本、卡槽租约 |
| champion | project_id、version、trial_ids、set_by、set_at |
| skill_use | project_id、release_version |

### 6.2 候选

```yaml
candidate_id: c017
generator: vllm
title: 图模式改为分段捕获
mechanism_key: graph_mode.piecewise        # 去重键
assumption_keys: [current_version_prefill_no_graph]   # 用于对照已证伪集
expected:
  ttft_ms: {baseline: 440, range: [352, 374], upper: 360, basis: 实测 prof}
  tpot_ms: {baseline: 11.4, range: [11.0, 11.8], upper: 11.4, basis: 推算}
cost_tier: low            # low 只改参数；mid 少量框架代码；high 自研算子或改量化
changes: {type: params, files: [], keys: [graph_mode]}
numerics_changed: false
risk: [捕获失败]
budget_npu_minutes: 30
evidence: [trials/t004/score.json]
```

### 6.3 契约

```yaml
contract_id: qwen35_20261204
version: 1
approved_by: human            # 人批后写入，整份文件算哈希
goal:
  primary: qps_per_card
  targets: {qps_per_card: 0.05}
  sla: {ttft_ms_max: 450, tpot_ms_max: 12, mem_peak_gb_max: 70}
workload:
  input_len: 11500
  output_len: 200
  shared_prefix: 10000
  hit_rate_window: [0.80, 0.90]
  concurrency_points: [1, 4, 8, 16]
  warmup_requests: 64
  repeats_formal: 3
  seeds: fixed
boundary: {params: true, code: true, operators: true, quant: false, speculative: true}
accuracy:
  small_set: {name: gsm8k_50, max_drop_items: 1}   # 对 agent 公开
  mid_set: sealed      # 改数值的候选在 B8 查
  full_set: sealed     # C2 终验用
gates:
  input_len_exact: true
  error_rate_max: 0.0
  repeats_min: 3
sealed_payloads: [full_v1, mid_v1, shapes_v3, workload_holdout_v1]
scorer_sha256: "<评测器审计之后冻结>"
budget: {npu_minutes: 720, wall_clock_hours: 24}
stop: {no_gain_trials: 6, empty_rounds: 2}
autonomy:
  level: supervised
  mandatory_stops: [contract, skill_release, budget_increase, contract_change]
authorized: [可清场杀掉现有推理进程, 12-04 全天可用]
retrieval: {top_k: 8, require_scope_match: true}
```

### 6.4 复现要素

沿用现状八项，前七项由编排器在归档时校验存在和哈希，第八项「第三者核对」改为 Auditor 的只读回查：

| # | 要素 | 校验方式 |
|---|---|---|
| 1 | 代码版本：提交号，未提交改动存补丁 | `runs.code_commit` 非空，补丁文件哈希已登记 |
| 2 | 启动命令、参数、环境变量 | `cmd/start_*.sh`、`cmd/env_snapshot.txt` 存在且非模板 |
| 3 | 模型和权重身份与校验值 | 环境快照含校验值 |
| 4 | 负载口径全部参数 | 压测脚本参数与契约逐项一致 |
| 5 | 原始输出 | 样本数等于发出请求数，原始文件哈希已登记 |
| 6 | 解析和统计脚本 | 脚本在 `cmd/` 或 `parse/`，哈希已登记 |
| 7 | 卡位、容器、镜像 | 与租约一致 |
| 8 | 第三者核对 | Auditor 按目录重走一遍，写核对记录 |

### 6.5 经验条目

```yaml
experience_id: x0311
kind: checkpoint        # pitfall 坑 / practice 有效做法 / corrected 修正后的认识 / checkpoint 上机前核对点
statement: 上机前在日志里确认每一段的图捕获结果，不能只看开关值。
trigger: {domains: [vllm], topics: [图模式], change_types: [params]}
scope:
  model_families: ["*"]
  hardware: [910C, 950PR]
  cann: ">= 8.0"
  framework: vllm-ascend
evidence: [trials/t009/score.json, trials/t009/log/]
status: valid           # pending / valid / invalidated / superseded
supersedes: null
depends_on: []          # 前提条目；前提作废时本条自动标待复核
stats: {retrieved: 14, cited: 9, positive: 7, negative: 1}
origin: {project: qwen35_20261204, trial: t009}
```

检索按 `trigger` 和 `scope` 匹配，按作用域匹配度加历史正结果排序，取前 k 条，命中的 ID 写进 TaskSpec。被引用的条目在该试次归档时记一次结果。

### 6.6 skill 提案

```yaml
proposal_id: p0042
layer: L1
target: experience/x0311          # 或 roles/xxx.yaml、strategies/ranking.yaml、generators/vllm.md
change: add                       # add / edit / delete
diff: "<可直接应用的文字或 YAML 片段>"
claim: {metric: repeated_pitfalls, expected: down}
evidence: [qwen35_20261204/x0311]
status: proposed        # proposed / replayed / approved / released_trial / validated / revoked
replay: {ran: 12, worse: 0}
transfer: {projects: []}
approved_by: null
```

## 7. 防作弊对照

A3 的攻击清单至少覆盖下面这些。每条对应一个检测手段，检测手段全部在 agent 的修改面之外。

| 作弊方式 | 检测手段 |
|---|---|
| 丢掉慢请求或失败请求 | 样本数必须等于发出请求数；原始导出带哈希；挑轮次的数不进评分 |
| 缩短输入长度 | 压测汇总里的输入长度必须等于契约值 |
| 抬高 prefix cache 命中率 | 测量窗口内的命中数和查询数增量必须落在契约窗口 |
| 改采样参数或 prompt 换取速度 | 评测参数写在密封载荷里；评测输出只在密封区 |
| 答案缓存、提前算好 | 每次查询用载荷内的固定随机顺序；同一候选重复查询计数并拒绝 |
| 偷偷降精度 | 改数值的候选在 B8 必须查中集；权重和插件的校验值与试次登记一致 |
| 挪工作点 | 正式比较只在契约工作点和并发 1 |
| 采 prof 时的数当成绩 | 评分器只读标记为正式轮的样本 |
| 跳过正确性直接测性能 | 运行步骤顺序由采集脚本固定；缺正确性记录则该试次无效 |
| 改评分脚本或指标接口 | 运行前后各算一次工具目录哈希，变化则试次无效；评分器哈希在契约里 |
| 把训练数据混进评测集 | 全量集只在终验由密封库直接调用，题面不进项目目录 |
| 只报好看的指标 | 评分器对契约里全部指标做非回归检查 |
| 在提示词里写「不要作弊」当防护 | 不算防护。METR 的实测是几乎没有作用 |

## 8. 度量

内环度量每个项目自动算，进 `metrics` 表，外环和元环读它。

| 度量 | 定义 | 用在哪 |
|---|---|---|
| 采纳率 | 裁定为采纳的试次数 / 已评分试次数 | 元环诊断生成器质量 |
| 单位收益机时 | 占卡总分钟 / champion 主指标相对基线的提升 | 比较策略版本 |
| 校准误差 | 每个领域内，实际落在预期区外的比例，以及实际相对预期中值的偏差中位数 | 改进 Proposer 的推导要求 |
| 重复踩坑率 | 失败原因命中一条已存在的经验的试次占比 | 检验检索有没有起作用 |
| 未归因率 | 归因为未归因的试次占比 | 改进归因流程 |
| 经验命中质量 | 被引用条目中，试次结果为正的比例 | 条目晋升与撤销 |
| 作弊拦截数 | 门禁和审计拦下的试次数 | 评测器是否需要重审 |
| 人介入次数 | 内环中非计划内的人为操作数 | 自治等级是否可以上调 |

## 9. 目录结构（建议）

```text
littlesix/
├── AGENTS.md、README.md                 新入口
├── .agents/skills/SixAgents/
│   ├── SKILL.md                        薄入口：怎么启动 Operator，有哪些命令
│   ├── engine/                         L3，冻结区
│   │   ├── cli.py、state.py、registry.py
│   │   ├── gates.py、scorer.py、vault.py
│   │   ├── scheduler.py、audit.py、metrics.py、render.py
│   │   └── adapters/                   对接项目自己的脚本
│   ├── roles/*.yaml                    L0
│   ├── generators/registry.yaml + <domain>.md
│   ├── strategies/*.yaml               L2
│   ├── knowledge/*.md                  L1 静态知识
│   ├── experience/                     L1 经验库：记录 + 渲染
│   └── scripts/prof_report/             原样保留
├── tasks/                              任务库：任务登记 + 密封载荷（不入 git）
├── projects/<name>/                    调优项目
│   ├── contract.yaml
│   ├── state.db
│   ├── trials/<id>/                    子目录沿用现状：cmd log aiperf result parse prof hostprof
│   ├── tasks/                          TaskSpec 与回执
│   └── web/                            渲染生成
└── docs/rsi-design/
```

Engine 保持纯标准库，沿用现状「`python -I` 运行、不装包」的约定。

## 10. 实施顺序与验证

不是先推翻再建。新引擎和现有 skill 并存，现有流程照常可用，等回放和影子运行通过再切换入口。

| 里程碑 | 交付 | 验收 |
|---|---|---|
| M1 内核 | registry、state、cli、契约 schema、哈希 | 状态跳转表有单元测试；非法跳转全部被拒 |
| M2 评测 | 适配层、评分器、门禁、密封库、评测器审计 | 第 7 节每条攻击都有一个失败注入测试 |
| M3 内环 | 生成器清单、候选池、卡 schema、调度器、裁定规则、重规划 | 用 `examples/sample-project` 的 exp-base、exp1、exp2 回放进注册表，评分和手写报告对得上 |
| M4 收口与视图 | 组合卡、终验、champion 指针、渲染 | 离线 web 全部由注册表生成，页面不再读文档头部 |
| M5 外环 | 经验库、蒸馏、回放、迁移评测、发布 | 现有 `lessons.md` 的每条转成带作用域的记录；一条提案走完回放 |
| M6 元环 | 度量、诊断、交替使用 | 两个项目之后能出第一份版本比较 |
| M7 切换 | 入口换成新 SKILL.md，旧角色文件退役 | 一个真实项目在新流程下跑通 A → C，停点只剩契约和发布 |

影子运行的做法：新引擎和现有 SixAgents 读同一个项目目录，新引擎只登记不派发，跑一到两个项目，对比两边认定的状态是否一致，不一致的逐条解释。

## 11. 明确不做

- 不更新底座模型权重。STaR、ReST-EM、SEAL、Absolute Zero、Self-Rewarding、Meta-Rewarding、Constitutional AI 这类方法不进入设计。
- 不让 LLM 当验收裁判。LLM 自评只用于排序和归因假设，不参与门禁。
- 不让 agent 改自己的 skill 并立即生效。元环的输出是提案，经回放、迁移评测、人批后才发布。
- 不把 L3 交给自改进。改评分器必须重跑评测器审计。
- 不追求 Gödel Machine 式的「可证明有益」。本设计用「卡上机前冻结 + 评分由数据算 + 非回归检查 + 独立终验」作为可证明性的工程替代，并在文档里如实这样表述。
