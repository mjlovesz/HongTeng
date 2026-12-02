# 派工说明的格式

项目角色每次派发子代理，消息按这个格式写。子代理每次返回，也按固定格式。两边格式固定，交接才不会走样。

路径一律用正斜杠。

## 派发消息

```text
你是 LiuStarAgents 的【角色名】。
角色文件：<skill目录>/roles/<文件>.md。先读它，以及它要求你读的文件。
本次任务：<一句话，只有一个明确产出>。
输入（只读）：
  - <路径>
产出（写入）：<路径>，用模板 <skill目录>/templates/<模板>.md
边界：<这次不许做的事>
完成后按返回格式回复。
```

要点：

- 输入给路径，不转述内容。子代理自己读原文件，避免转述走样。
- 产出路径和模板写死。子代理不自己决定放哪。
- FO 的分析任务可以同时派多个。测试任务一次只派一个。
- 需要子代理用某个 skill 时，在“边界”后面加一行“可用 skill：…”，并确认这个 skill 在当前项目里装了。

## 返回消息

```text
产出：<路径，或“无”>
结论：<最多三句>
阻塞或未验证：<没有就写“无”>
机时需求：<测试和自测任务填，其他写“无”>
```

## 例子

派发：

```text
你是 LiuStarAgents 的【vllm FO】。
角色文件：.agents/skills/LiuStarAgents/roles/fo/vllm.md。先读它，以及它要求你读的文件。
本次任务：基于基线和模型结构报告，完成 vllm 方向的分析。
输入（只读）：
  - C:/work/proj/reports/需求确认单.md
  - C:/work/proj/exps/exp-base/RESULT.md
  - C:/work/proj/reports/模型结构报告.md
  - C:/work/proj/EXPERIENCE.md
产出（写入）：C:/work/proj/reports/分析报告_vllm.md，用模板 .agents/skills/LiuStarAgents/templates/分析报告.md
边界：不连远端，不改代码。
完成后按返回格式回复。
```

返回：

```text
产出：C:/work/proj/reports/分析报告_vllm.md
结论：decode 侧每步有约 3 ms 的图前准备空泡，占单步 7%【实测】。首选实验是把图模式从 FULL_DECODE_ONLY 改为 FULL_AND_PIECEWISE。预计 TTFT 降 15% 到 20%，推导见报告第 4 节。
阻塞或未验证：P 侧同样的改法在旧版本上实测为负收益，需要本轮重测。
机时需求：无
```
