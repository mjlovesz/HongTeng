# SixAgents

推理性能调优的多角色协同 skill，用于昇腾 NPU 上的大模型推理。

主会话担任项目角色，按六个阶段推进：需求、基线、分析、实验、汇总、报告。技术判断来自 SE 子代理。测试子代理负责环境摸底、权威基线和最终独立验收；各方向 FO 子代理负责分析、开发，并在向项目申请获批卡槽和机时后自行上机跑实验。质量管理子代理在任一子代理累计有效执行满 30 分钟时检查一次，看有没有跑歪。

五个特点：

- 每个实验理论先行。上机前写预期和推导，出结果后逐项对比。不一致必须归因，理论错了更新经验库。
- 实验目录必须能复现。实验报告里有八项复现清单，全勾才算完成。
- 最终方案要过一次独立验收。SE 把采纳的改动写进最终实验卡，放在 `exps/exp-final/`，由测试复测并出验收报告。
- 每份人看的文档都有模板。一个脚本把所有文档生成一个离线 web 页，能看进度，也能读报告。
- 经验会留给后面的项目。项目结束时 SE 把通用的经验挑出来，经用户同意后回流到 skill 的经验清单和角色文件，后面的项目开工就读到。

## 目录

```text
littlesix/
├── README.md           本文件
├── AGENTS.md           主会话入口
├── examples/
│   └── sample-project/ 样例项目，含已生成的 web/index.html
└── .agents/skills/SixAgents/
    ├── SKILL.md        入口：流程、角色、规则、文档约定
    ├── roles/          角色文件。fo/registry.md 是 FO 清单，可增减
    ├── templates/      13 个模板
    ├── knowledge/      口径、实验目录、理论先行、profiling（含 prof-report/）、远端操作、代码管理、经验清单（踩坑与有效做法）、CANNBot 分配
    └── scripts/        new_exp.py 建实验目录；prof_report/ 模型结构与算子耗时树表；web.py 生成 web
```

## 怎么用

1. 在这个目录下打开 ZCode。skill 放在 `.agents/skills/`，ZCode 会自动识别。
2. 在别的项目里用，把 `.agents/skills/SixAgents` 整个目录复制到那个项目的 `.agents/skills/` 下。
3. 新开一轮对话，说调优需求，或者输入 `/skill SixAgents <你的需求>`。
4. 主会话会先确认项目目录，建 `PROJECT.md`，然后从需求阶段开始派发。

脚本用纯标准库，`python -I` 运行，不需要装包。

## CANNBot 的 skill

分配表在 `knowledge/cannbot-map.md`。CANNBot skill 安装在当前项目的 `.zcode/skills/`（共 210 个），由 `.gitignore` 忽略，不纳入 git 管理。要在别的项目里用，复制到目标项目的 `.zcode/skills/` 下即可。

## 设计上没做的事

- 没有台账系统。记录只有两类：有模板的文档，和每个实验自己的目录。
- 没有常驻的调度进程。项目角色就是主会话，其他角色按需派发，做完返回就结束。
- 不自带压测、profiling、启停脚本。这些用项目自己的，路径写在需求确认单里。
- 不含任何机器地址、容器名、凭据。这些写在项目的需求确认单里。
- 不自动改自己。skill 文件只在用户同意经验回流后修改，见 `SKILL.md` 的“经验回流”。
