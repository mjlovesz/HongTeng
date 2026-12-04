# rsi_demo_20261204：引擎状态

本文件由编排器从注册表生成，不要手改。

## 当前

- 阶段：done（内环停止原因：human_stop）
- 预算：批准 720 分钟，已用 80，剩余 640
- 工作点：并发 8
- champion：版本 1，基线试次 t001，组合 t002，已通过终验

| 指标 | 中位数 | 波动范围 |
|---|---|---|
| ttft_ms | 310 | 308.76 到 311.24 |
| qps_per_card | 0.188 | 0.188 到 0.188 |
| throughput_tok_s | 150.4 | 150.4 到 150.4 |
| tpot_ms | 11.2 | 11.155 到 11.245 |

## 试次

| 试次 | 标题 | 状态 | 裁定 | 归因 | 主指标实际 | 预期 |
|---|---|---|---|---|---|---|
| t001 | 基线 | 已归档 | — | — | 334.9 | — |
| t002 | 图模式改为分段捕获 | 已归档 | 采纳 | consistent | 310 | 区间内 |
| t003 | 只融合 RMSNorm 算子 | 已归档 | 不采纳 | theory | 341 | 区间外 |

## 经验条目

| 编号 | 类型 | 结论 | 状态 | 检索 | 引用（正/负） |
|---|---|---|---|---|---|
| x001 | corrected | 估图模式的收益前，先把图前准备按来源拆开 | valid | 2 | 0 / 0 |
| x002 | pitfall | 只融合 RMSNorm 时，算子省下的时间被图前准备吃掉，端到端没有收益 | valid | 1 | 0 / 0 |

## 度量

| 度量 | 值 |
|---|---|
| trials | 2 |
| scored | 2 |
| adoption_rate | 0.5 |
| gain_per_npu_minute | 0.000929 |
| calibration_error | 0.25 |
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
| k003 | propose | vllm | done | 1 |
| k004 | plan_card | t002 | done | 1 |
| k005 | review_card | t002 | done | 1 |
| k006 | implement | t002 | done | 1 |
| k007 | execute | t002 | done | 1 |
| k008 | verdict | t002 | done | 1 |
| k009 | propose | vllm | done | 1 |
| k010 | plan_card | t003 | done | 1 |
| k011 | review_card | t003 | done | 1 |
| k012 | implement | t003 | done | 1 |
| k013 | execute | t003 | done | 1 |
| k014 | verdict | t003 | done | 1 |
| k015 | propose | vllm | done | 1 |
| k016 | plan_final | — | done | 1 |
| k017 | review_final | final-1 | done | 1 |
| k018 | execute_final | final-1 | done | 1 |
| k019 | distill | — | done | 1 |
