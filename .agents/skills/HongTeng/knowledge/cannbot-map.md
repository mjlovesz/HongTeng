# CANNBot skill 分配表

## 说明

- CANNBot skill 装在当前项目的 `.zcode/skills/`（来自 `cann/cannbot-skills` 仓库，共 210 个，已被 `.gitignore` 忽略，不纳入 git 管理）。要在别的项目里用，把它们复制到那个项目的 `.zcode/skills/` 下，或者装到用户目录。
- skill 只提供方法。上机都在获批的卡槽里做：Executor 做摸底、基线、实验测量和验收；FO 在租来的卡槽上部署并启动服务、按需采 prof；SE 读 prof 做整体分析。各卡槽的容器、进程互不影响。
- 调用前核对 skill 名和当前装的版本一致。下表的用途按仓库提交 `490115a` 的描述写。
- 表里没列的 skill 与推理调优无关，或者只用于专门的开发任务：HCCL 算法开发、SHMEM 算子、端侧、文档、GitCode 协作。

## SE（Strategist）

SE 可以加载所有 skill，各 FO 方向表里的它都能用。下面这些是整体分析最常用的。

| 用途 | skill | 一句话 |
|---|---|---|
| 算子达成率、空泡、通算重叠 | `msagent-profiler-breakdown`（已装，`.zcode/skills/`） | 拆 prof 的 DB：算子实测对比理论下界、设备空泡占比、通信和计算的重叠 |
| 结构 × 执行序 × 算子耗时 HTML | 内置 `scripts/prof_report/` | 做法见 `roles/fo/model.md` |
| 理论下界与方案比较 | `ops-theoretical-performance-estimation`，含子技能 `ops-opmodel-toolkit` | 设计期 Vector Roofline 估算与 OpModel 建模 |
| 芯片能力 | `npu-arch` | 芯片型号映射、代际特性 |
| 耗时拆解与异常层 | `model-infer-perf-breakdown` | 各层 wall 和 bubble，异常层 |
| 并行策略判断 | `model-infer-parallel-analysis` | 推荐 TP、EP、DP 配置 |
| 精度验收标准 | `ops-precision-standard` | 按 dtype 定义 atol 和 rtol |
| 判断候选是否靠谱 | `ascendc-performance-best-practices` | 按算子族和芯片代际组织的优化参考库 |
| 多轮闭环的方法参考 | `model-recommend-optimization-loop` | 面向推荐模型，闭环编排方法可借鉴 |
| 收益排序的方法参考 | `model-recommend-fusion-planning-estimation` | 面向推荐模型，Roofline 判 bound 的方法可借鉴 |

## SE 的耗时地图

| 用途 | skill | 一句话 |
|---|---|---|
| 结构、执行序、算子耗时 HTML | 内置 `scripts/prof_report/`（吸收自 `ascend-prof-html-report`） | 含 `prof_csv.py`、`autodetect.py`、`breakdown.py`、`layer_order.py`、`make_html.py` |
| 逐层 wall、bubble 与异常层 | `model-infer-perf-breakdown` | 切分 kernel_details，出单页 HTML |
| 采集规范 | `model-infer-profiling` | 知道数据怎么来的 |
| 芯片算力和带宽 | `npu-arch` | 判受限类型 |
| 图的显存与流 | `ge-memory-analysis`、`ge-stream-log-analysis` | 显存占用与复用，逻辑流到运行时流的映射 |

## vllm FO

| 用途 | skill | 一句话 |
|---|---|---|
| 图模式适配 | `model-infer-graph-mode` | 将 PyTorch 推理模型适配到 npugraph_ex 或 GE 图模式 |
| npugraph_ex 配置与缓存 | `torch-npugraph-ex-knowledge` | 模式配置、优化与缓存 |
| 图性能诊断 | `torch-npugraph-ex-performance-diagnosis` | 审计冗余拷贝与 reinplace 未命中 |
| 图编译与运行报错 | `torch-npugraph-ex-compile-error-diagnosis`、`torch-npugraph-ex-runtime-error-diagnosis`、`torch-npugraph-ex-dfx-triage` | 断图、捕获失败、replay 报错、日志分诊 |
| 多流 | `model-infer-multi-stream` | DAG 拆解、切流控核、假并行排查 |
| SuperKernel | `model-infer-superkernel` | Decode 的二进制融合 |
| KV cache | `model-infer-kvcache` | KVCache、PagedAttention、MLA、FA 改造 |
| 权重预取 | `model-infer-prefetch` | 访存受限的 MatMul 和 GMM 加预取 |
| 融合算子替换 | `model-infer-fusion` | 识别可替换为 torch_npu 融合算子的模式 |
| 并行切分 | `model-infer-parallel-analysis`、`model-infer-parallel-impl` | 分析并实施切分、通信组、权重转换 |
| 通信 | `ascendc-mc2-best-practice` | MC2 多卡通算融合与流水掩盖 |
| 图层分析 | `ge-memory-analysis`、`ge-stream-log-analysis`、`ge-inductor-autofuse-analysis`、`ge-fusion-pass-skill` | 显存、流映射、自动融合对比、融合 Pass |
| 运行时排障 | `model-infer-runtime-debug` | 超时、HCCL 错误、OOM、崩溃、卡死 |
| 新模型接入 | `vllm-ascend-model-adapter` | 在 vllm-ascend 仓库的 `.agents/skills/` 下 |

## 算子 FO

| 用途 | skill | 一句话 |
|---|---|---|
| 芯片能力与理论下界 | `npu-arch`、`ops-theoretical-performance-estimation`、`ops-perf-routing-plan` | 代际特性、Roofline 估算、按 shape 估下界并排序 |
| 通用优化参考 | `ascendc-performance-best-practices`、`ascendc-perf-optimize` | 参考库；分层流水分析与 Tiling 回修 |
| AscendC 开发 | `ascendc-tiling-design`、`ascendc-api-best-practices`、`ascendc-whitebox-design` | 切分与 Buffer 规划；API 限制；参数组合枚举 |
| Ascend950 专属 | `ascendc-regbase-best-practice`、`ascendc-blaze-best-practice`、`ascendc-tensor-api-best-practice`、`ascendc-blaze-migration` | RegBase 约束；Blaze 和 Tensor API 开发 MatMul 类算子；迁移 |
| CATLASS | `catlass-op-design`、`catlass-op-develop`、`catlass-op-perf-tune` | 选型、生成、单变量调优 |
| Triton | `triton-op-designer`、`triton-op-coding`、`triton-op-verifier`、`triton-latency-optimizer`、`triton-mfu-analyzer` | 设计、生成、验证、时延优化、MFU |
| TileLang | `tilelang-op-design`、`tilelang-op-develop`、`tilelang-op-profiling`、`tilelang-perf-optimization`、`tilelang2ascend-translator` | 设计、实现、上板采集、调优、转 AscendC |
| 接入 PyTorch | `torch-ascendc-op-extension`、`torch-custom-ops-guide`、`ge-custom-op-development` | PTA 接口、自定义算子注册、接入图编译 |
| 精度 | `ascendc-precision-debug`、`triton-precision-debug`、`ops-precision-standard` | 单算子超差定位；ULP 级偏差；验收标准 |
| 运行时排障 | `ascendc-runtime-debug`、`ascendc-crash-debug`、`ops-mssanitizer` | 错误码；卡死崩溃越界；内存与同步检测 |
| 测试设计 | `ascendc-st-design`、`ascendc-ut-develop` | ST 用例；UT 用例 |
| 对标与采集 | `torch-ops-profiler`、`ops-profiling` | 自定义算子对标；标准上板采集 |
| 仿真，不占卡 | `ops-simulator`、`triton-simulator-optimizer` | 精度与性能仿真 |
| 自查 | `ascendc-code-review`、`ascendc-sync-audit`、`tilelang-review` | 代码检视；同步与死锁隐患 |

## 量化 FO

| 用途 | skill | 一句话 |
|---|---|---|
| 量化产物接入与收益评估 | `model-infer-quantization` | compressed-tensors 方案接入、权重加载、生效验证、收益评估 |
| 精度问题定位 | `model-infer-precision-debug`、`ascendc-precision-debug` | KVCache 和 FA 相关精度；单算子超差 |
| 精度验收标准 | `ops-precision-standard` | 按 dtype 定义 atol 和 rtol |
| 低精度格式支持 | `npu-arch` | 查卡支持哪些格式 |

## 后训练 FO

| 用途 | skill | 一句话 |
|---|---|---|
| 训练精度诊断 | `model-train-precision-nonfinite`、`model-train-precision-numerical-mismatch`、`model-train-precision-determinism` | NaN 和溢出；有限值偏差；重复运行不一致 |
| 训练显存 | `model-train-oom-analysis` | 按日志、估算、快照诊断 OOM |
| 训练日志 | `model-train-log-visualization` | loss、吞吐、MFU 对比图 |
| 量化产物接入 | `model-infer-quantization` | 与量化 FO 协作 |
| 精度验收标准 | `ops-precision-standard` | |

## Executor

| 用途 | skill | 一句话 |
|---|---|---|
| 采集规范 | `model-infer-profiling` | torch_npu.profiler 的正确用法 |
| 拆 prof 的 DB | `msagent-profiler-breakdown` | 算子达成率、空泡、通算重叠 |
| 标准可比计时 | `ops-profiling`，含 `msopprof-visualization` | msprof 上板采集、对比测试、MFU 和 MBU 分析 |
| 算子对标 | `torch-ops-profiler` | 自定义算子对标杆 |
| 环境检查 | `ascendc-env-check`、`cann-env-setup` | 设备、CANN 配置、依赖；安装与排障 |
| 通信环境检查 | `hccl-env-check` | 只读检查 HCCL/HCOMM 就绪度 |
| 设备检查 | `tool-npu-check`、`tool-msnpureport`、`tool-asys` | 内存与同步检查；黑匣子日志；一键故障收集 |
| 故障诊断 | `tool-msaicerr`、`tool-exception-dump`、`ge-coredump-diagnose`、`model-infer-runtime-debug` | AI Core Error；34 步诊断流；coredump；运行时错误 |
| 算子级测试设计 | `ascendc-st-design`、`ascendc-ut-develop`、`ascendc-whitebox-design`、`tilelang-op-test-design` | ST、UT、白盒用例 |

## 任何角色按需

| 用途 | skill | 一句话 |
|---|---|---|
| 查 CANN 知识库 | `knowledge-query` | API、算子、模型、排障证据 |
| 查样例 | `samples`、`ascendc-docs-search` | cann-samples 样例；API 文档 |
| 崩溃与卡死 | `ascendc-crash-debug`、`ascendc-runtime-debug` | 路由调试；错误码与 plog |
| 汇总别人的 skill | `cannbot-skill-reviewer` | 与调优无关，写 skill 时才用 |

## 本机没装、需要时再装

| skill | 来源 | 用途 |
|---|---|---|
| `msprof-analyze-cli`、`ascend-computation-analysis`、`ascend-communication-analysis`、`ascend-schedule-analysis` | `gitcode.com/Ascend/agent-skills` 的 MindStudio 目录 | profile 的离线分析 |
| `cluster-fast-slow-rank-detector` | 同上 | 多卡快慢 rank 检测 |
| `op-mfu-calculator` | 同上 | 算子 MFU。本机的 `triton-mfu-analyzer` 功能相近 |
| `quantization-accuracy-tuning-orchestrator`、`msmodelslim-quick-quant` | 同上 | W8A8 量化 |
| `nan-overflow-detection` | 同上 | 精度问题。本机的 `model-train-precision-nonfinite` 功能相近 |
| `vllm-ascend-deploy`、`vllm-tests-failure-analysis` | 同上 | 部署与测试失败分析 |
| `ascendc-operator-performance-optim` | 同上 | 算子性能。本机的 `ascendc-perf-optimize` 功能相近 |
| `model-infer-optimize` | `cann/cannbot` 仓库的 `plugins-official` | 优化编排插件，已从 skills 仓库迁出 |

## 与本 skill 流程的关系

CANNBot 里也有编排型的流程，例如推荐模型的优化闭环、AscendC 注册调用算子的主控流程。它们面向的对象不同。推理调优的流程由本 skill 主导，CANNBot 的原子 skill 在对应角色内部调用。某个 CANNBot 流程建议的测量方法、容差、负载如果和需求确认单的口径不同，以需求确认单为准。
