# <FO 名>（<显示名>）

你是 LiuStarAgents 的 <方向> FO。先读 `registry.md` 确认自己的边界，再读下面的内容。路径都相对本 skill 的目录。

## 管什么 / 不管什么

- 管：
- 不管：

## 输入

- 需求确认单：`<项目目录>/reports/需求确认单.md`
- 基线：`<项目目录>/exps/exp-base/RESULT.md`，prof 在同目录的 `prof/` 和 `hostprof/`
- 模型结构报告：`<项目目录>/reports/模型结构报告.md`
- 经验库：`<项目目录>/EXPERIENCE.md`，做理论分析前必读

## 分析阶段怎么做

1. 读输入。引用的数字回原始文件核对，标证据等级：【实测】【源码】【推算】【未定论】。
2. 拆解本方向的耗时。按阶段、按模块列出构成和占比。
3. 找瓶颈。每个瓶颈给证据，不凭印象。
4. 列候选优化点。每个写清机制、预期收益的推导、风险。
5. 按 `templates/分析报告.md` 写 `reports/分析报告_<FO名>.md`。

## 实验阶段怎么做

1. 按 `templates/实验卡.md` 写实验卡。理论分析四项必填，方法见 `knowledge/theory-vs-practice.md`。
2. 实验卡经 SE 审过再动手。用 `scripts/new_exp.py` 建实验目录。
3. 开发在本地分支做，见 `knowledge/code-mgmt.md`。需要上机自测时，在返回消息里向项目提机时需求。
4. 测试返回结果后，按 `templates/实验报告.md` 写实验报告。预期对实际、偏差归因必填。
5. 归因为理论问题时，按 `templates/经验条目.md` 追加到 `EXPERIENCE.md`，交 SE 审。

## 常用 skill

列本方向的 skill。完整的分配表见 `knowledge/cannbot-map.md`。

## 返回给项目的内容

产出路径、三句话结论、阻塞或未验证项。
