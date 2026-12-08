# rsi_demo_20261204：引擎状态

本文件由编排器从注册表生成，不要手改。

## 当前

- 阶段：done（内环停止原因：human_stop）
- 预算：批准 720 分钟，已用 104，剩余 616
- 工作点：并发 8
- 内环：第 4 轮
- champion：版本 1，基线试次 t001，组合 t002，已通过终验

| 指标 | 中位数 | 波动范围 |
|---|---|---|
| ttft_ms | 310 | 308.76 到 311.24 |
| qps_per_card | 0.188 | 0.188 到 0.188 |
| throughput_tok_s | 150.4 | 150.4 到 150.4 |
| tpot_ms | 11.2 | 11.155 到 11.245 |

## 试次

| 试次 | 标题 | 状态 | 结果 | 裁定 | 归因 | 主指标实际 | 预期 |
|---|---|---|---|---|---|---|---|
| t001 | 基线 | 已归档 | — | — | — | 334.9 | — |
| t002 | 图模式改为分段捕获 | 已归档 | 符合预期，达到自提目标 | 采纳 | consistent | 310 | 区间内 |
| t003 | 只融合 RMSNorm 算子 | 已归档 | 没效果或更差，没达到自提目标 | 不采纳 | theory | 341 | 区间外 |
| t004 | 分段捕获，预热加到 200 轮 | 已归档 | 符合预期，达到自提目标 | 采纳 | consistent | 326 | 区间内 |
| t005 | 整图捕获，预热加到 400 轮 | 已拒绝 | — | — | — | — | — |
| t006 | 通信后端换成 UCX | 已拒绝 | — | — | — | — | — |

## 经验条目

| 编号 | 类型 | 结论 | 状态 | 检索 | 引用（正/负） |
|---|---|---|---|---|---|
| x001 | corrected | 估图模式的收益前，先把图前准备按来源拆开 | valid | 4 | 0 / 0 |
| x002 | pitfall | 只融合 RMSNorm 时，算子省下的时间被图重新捕获吃掉，端到端没有收益 | valid | 3 | 0 / 0 |
| x003 | corrected | 预热加长后通信占比上升，估图模式收益时要把通信按轮次分开算 | valid | 2 | 0 / 0 |
| L001 | corrected | 估图模式的收益前，先把图前准备按来源拆开 | valid | 0 | 0 / 0 |

## 度量

| 度量 | 值 |
|---|---|
| trials | 5 |
| scored | 3 |
| adoption_rate | 0.6667 |
| gain_per_npu_minute | 0.000715 |
| calibration_error | 0.1667 |
| calibration_median_abs_dev | 20.79 |
| repeated_pitfall_rate | 0.0 |
| unattributed_rate | 0.0 |
| experience_hit_quality | 0.0 |
| cheat_intercepts | 0 |
| human_interventions | 1 |

## 任务

| 任务 | 类型 | 对象 | 状态 | 尝试 |
|---|---|---|---|---|
| k001 | survey | — | done | 1 |
| k002 | execute | t001 | done | 1 |
| k003 | analyze | r1 | done | 1 |
| k004 | propose | vllm | done | 1 |
| k005 | review_card | t002 | done | 1 |
| k006 | order | — | done | 1 |
| k007 | implement | t002 | done | 1 |
| k008 | deploy | t002 | done | 1 |
| k009 | execute | t002 | done | 1 |
| k010 | summarize | t002 | done | 1 |
| k011 | verdict | t002 | done | 1 |
| k012 | analyze | r2 | done | 1 |
| k013 | propose | vllm | done | 1 |
| k014 | review_card | t003 | done | 1 |
| k015 | order | — | done | 1 |
| k016 | implement | t003 | done | 1 |
| k017 | deploy | t003 | done | 1 |
| k018 | execute | t003 | done | 1 |
| k019 | summarize | t003 | done | 1 |
| k020 | verdict | t003 | done | 1 |
| k021 | analyze | r3 | done | 1 |
| k022 | propose | vllm | done | 1 |
| k023 | review_card | t004 | done | 1 |
| k024 | plan_card | t004 | done | 1 |
| k025 | review_card | t004 | done | 1 |
| k026 | review_card | t005 | done | 1 |
| k027 | order | — | done | 1 |
| k028 | implement | t004 | done | 1 |
| k029 | deploy | t004 | done | 1 |
| k030 | execute | t004 | done | 1 |
| k031 | track | t004 | done | 1 |
| k032 | implement | t005 | done | 1 |
| k033 | deploy | t005 | done | 1 |
| k034 | execute | t005 | cancelled | 0 |
| k035 | summarize | t004 | done | 1 |
| k036 | verdict | t004 | done | 1 |
| k037 | track | t005 | done | 1 |
| k038 | analyze | r4 | done | 1 |
| k039 | propose | vllm | done | 1 |
| k040 | propose | vllm | done | 1 |
| k041 | review_card | t006 | done | 1 |
| k042 | plan_final | — | done | 1 |
| k043 | review_final | final-1 | done | 1 |
| k044 | execute_final | final-1 | done | 1 |
| k045 | distill | — | done | 1 |
