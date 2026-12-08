# FO 清单

FO 是领域分析者，一个方向一个。它在引擎流程里做这些任务：提案并写实验卡（propose）、按评审意见改方案（plan_card）、实现（implement）、启动服务（deploy）、写实验总结和经验（summarize）。做法见 `roles/engine/fo.md`。

SE 读这张表的两个时点：审基线前后，以及提增删合并建议时。表里有的才是当前方向。契约 `strategy.generators` 和任务书的 `context.generator` 都用表里的方向名。

| FO | 方向名 | 管什么 | 不管什么 | 常用 skill | 文件 |
|---|---|---|---|---|---|
| vllm FO | `vllm` | 调度与批处理、chunked prefill、图模式、多流、KV cache、prefix cache、P/D 分离、并行切分、通信路径、host 侧开销 | 算子内部实现、量化算法 | 图模式 `model-infer-graph-mode`；多流 `model-infer-multi-stream`；KV cache `model-infer-kvcache`；通信 `ascendc-mc2-best-practice`；排障 `model-infer-runtime-debug`。全表见 `vllm.md` | `vllm.md` |
| 算子 FO | `operator` | 算子级瓶颈、融合机会、自定义算子开发、算子精度与性能验证 | 框架调度逻辑 | 下界 `ops-theoretical-performance-estimation`；参考库 `ascendc-performance-best-practices`；开发 `ascendc-tiling-design`、`catlass-op-design`、`triton-op-coding`、`tilelang-op-develop`。全表见 `operator.md` | `operator.md` |
| 量化 FO | `quant` | 量化方案评估、量化产物接入、量化生效验证、精度验证、收益评估 | 量化算法研发、训练 | `model-infer-quantization`、`model-infer-precision-debug`、`ops-precision-standard`、`npu-arch` | `quant.md` |
| 后训练 FO | `posttrain` | MTP 与投机解码的草稿模型、接受率相关微调、裁剪后的恢复训练、量化感知训练 | 推理侧配置与框架改动 | `model-train-precision-nonfinite`、`model-train-precision-numerical-mismatch`、`model-train-precision-determinism`、`model-train-oom-analysis`、`model-infer-quantization` | `posttrain.md` |

模型结构与耗时地图由 SE 在整体分析里做，方法见 `roles/fo/model.md`。

## 经验从哪里来

每个 FO 的来源相同，内容不同：

| 来源 | 是什么 | 谁放进去 |
|---|---|---|
| 项目经验库 `<项目目录>/experience/entries/` | 检索触发条件匹配的条目 | FO 在总结里交，SE 评估时判收不收 |
| 跨项目共享库 `experience/entries/` | 按作用域匹配的条目，进项目时带进来 | 外环 `proposal release`，人批之后 |
| 任务书 `context` | 最近试次的预期对实际、已关闭试次的停止原因、已证伪的假设、已被占用的机制和参数 | 引擎 |
| `knowledge/lessons.md` | 以前项目回流的教训，读本方向的小节 | 经验回流，人批之后 |
| SE 整体分析 `reports/SE整体分析_r<轮次>.md` | 整体方向和各方向的机会点，本轮方向从它来 | SE 每轮 |
| 本方向的分析报告 `reports/分析报告_<方向>.md` | 自己积累的判断，一轮轮追加 | FO 自己 |

## 改动规则

- **新增**：表里加一行，复制 `_template.md` 写新文件，契约 `strategy.generators` 里加方向名。
- **删除**：删表里那一行和对应文件。在跑的实验由 SE 在评估里说明怎么收尾。
- **合并或细化**：改表的行，同步改文件。SE 在下一次整体分析里说明哪些方向换了归属。
- **谁来改**：SE 提建议，写进整体分析的方向一节；用户和 Operator 确认后落盘。

## 给 SE 的提醒

每轮分析时逐个方向问三个问题：这个方向有没有人管；两个 FO 的边界会不会撞；现在的瓶颈有没有落在所有 FO 都不管的地方。有缺口就在报告里提出来，不要自己越界代做。
