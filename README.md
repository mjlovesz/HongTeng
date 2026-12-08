# 红藤

昇腾 NPU 上大模型推理的性能调优。流程由代码引擎编排，技术判断由多角色子代理做。

用户说一句“优化某模型”，主会话担任 Operator，用引擎的命令行驱动流程：摸底、起草契约、跑基线、SE 审批基线、内环一轮轮做实验、终验、蒸馏经验。内环每轮 SE 从顶到底分析，各方向 FO 提实验，Reviewer 评审方案并每 30 分钟跟踪进展，Executor 测量，SE 评估总结。子代理按引擎发出的任务书干活，交回的文件由引擎校验和评分。人只在停点上做批准。

五个特点：

- 控制流在引擎里。每条命令幂等，状态都在项目的注册表里，任何一步中断，重跑同一条命令就接着走。
- 每个实验理论先行。上机前写预期区间和推导，卡冻结后记哈希。出结果后由评分器读原始样本算指标，实际落在区间外必须归因。
- 门禁在子代理的修改面之外。子代理只写任务书指定的文件。评分、门禁、预算、卡槽租约由引擎管，事件日志带哈希链。
- 最终方案要过一次独立终验。采纳的改动合成组合卡，由 Executor 独立复测，过了才切换 champion。
- 经验会留给后面的项目。项目结束时把经验蒸馏成 skill 提案，引擎做回放，人逐条批准后才发布。

## 目录

```text
littlesix/
├── README.md              本文件
├── AGENTS.md              主会话入口
├── docs/rsi-design/       工作流设计：设计文档、现状复用对照、论文依据
├── examples/
│   ├── sample-project/    旧流程的样例项目
│   └── rsi-demo/          引擎流程的演示项目（示例数据，不是实测）
└── .agents/skills/HongTeng/
    ├── SKILL.md           入口：Operator 做什么、角色文件索引、命令表、规则
    ├── engine/            编排器、评分器、门禁、注册表、密封库、命令行、离线 web。纯标准库
    ├── roles/             overview.md 是角色总表；operator.md 是主会话；engine/ 下是每种任务的角色；fo/ 是各方向
    ├── templates/         文档模板，含 contract.yaml
    ├── knowledge/         口径、理论先行、profiling（含 prof-report/）、远端操作、代码管理、经验清单、CANNBot 分配
    └── scripts/           check_contract.py 校验契约；prof_report/ 模型结构与算子耗时树表
```

## 怎么用

1. 在这个目录下打开 ZCode。skill 放在 `.agents/skills/`，ZCode 会自动识别。
2. 在别的项目里用，把 `.agents/skills/HongTeng` 整个目录复制到那个项目的 `.agents/skills/` 下。
3. 新开一轮对话，直接说调优需求，例如“优化 qwen3.8 模型”。
4. 主会话先摸底、起草契约，然后停下来等你拍板 SLA、负载口径、优化边界和停止点。拍板后它自己往下跑，只在停点上再找你。
5. 子代理之间的问答走本地对话服务器。宿主要登记一次 MCP 入口 `hongteng-dialog`，配置见 `SKILL.md` 的“对话服务器的 MCP 入口”。

进度看项目目录下 `web/index.html`。引擎流程长什么样，可以看演示项目：`python -I examples/rsi-demo/build.py`，然后打开 `examples/rsi-demo/project/web/index.html`。

脚本用纯标准库，`python -I` 运行，不需要装包。

旧的六阶段文档流程还留着：`roles/legacy/六阶段流程.md`，点名“用旧流程”才走。

## CANNBot 的 skill

分配表在 `knowledge/cannbot-map.md`。CANNBot skill 安装在当前项目的 `.zcode/skills/`（共 210 个），由 `.gitignore` 忽略，不纳入 git 管理。要在别的项目里用，复制到目标项目的 `.zcode/skills/` 下即可。

## 设计上没做的事

- 没有常驻的调度进程。引擎是命令行，跑完就退出；主会话负责驱动和派发。
- 不自带压测、profiling、启停脚本。这些用项目自己的，路径写在需求确认单里。
- 不含任何机器地址、容器名、凭据。这些写在项目的契约和需求确认单里，凭据不落盘。
- 不训练底座模型。
- 不让 agent 改自己的 skill 并立即生效。skill 提案经回放、人批才发布；`engine/` 不在自改进范围内，改它要人审代码。
