# kernel_details.csv 语义与时间线切分算法

## 0. 列名自动识别（prof_csv.py）

列名随时间/导出器漂移，`prof_csv.py` 用归一化（去空白、去大小写、去单位后缀）别名匹配：

| 规范字段 | 已支持别名 | 必需 |
|---|---|---|
| start | `Start Time(us)`, `Task Start Time(us)`, `Start Time(ns)`, `Task Start Time(ns)`, `Start Time`, `Task Start Time`, `Timestamp` | ✅ |
| dur | `Duration(us)`, `Task Duration(us)`, `Duration(ns)`, `Task Duration(ns)`, `Duration`, `Task Duration`, `Task Time(us)` | ✅ |
| type | `Type`, `OP Type`, `Op Type`, `Operator Type`, `Kernel Type` | ✅ |
| name | `Name`, `OP Name`, `Op Name`, `Kernel Name`, `Task Name` | 可选 |
| core | `Accelerator Core`, `Core Type`, `Core` | 可选(空) |
| blk | `Block Num`, `Block Dim` | 可选(空) |

单位：表头含 `(ns)` → ×1e-3 到 us；无单位标记时按 start 中位数 >1e17 判 ns（会打印提示）。
编码：`utf-8-sig`（吃 BOM），时间/时长字段 strip。多列/乱序天然兼容。
**新方言**：把列名加进 `ALIASES` 对应列表即可，逻辑不用动；缺必需列会报错并打印实际表头。

### 0.1 别名匹配失败时的自愈（数据形态推断）

推断在**跨文件均匀采样**（stride，最多 2000 行）上做，按优先级：
core（取值集与已知核名集合 `AI_CORE/AI_VECTOR_CORE/AI_CPU/COMMUNICATION/MIX_AIC/MIX_AIV` 的重合率≥50%）
→ start（数值列，且中位数≥1e8=epoch 量级，最大者胜）
→ dur（数值列；与按 start 排序后的相邻间隔相容率 + 与间隔正相关；要求基数>20、偏好小数——整数大值列是 Block/Wait）
→ type（标识符样式 ≥50%、基数≤500、重复≥3、**字符串更短者优先**——长串是完整 kernel 名）
→ name（剩余串列中最长者）→ blk（整数、最大 32~256）。

- 推断结果打印 `inferred/cached: {...}`，并按**表头指纹**写入 `scripts/prof_report/column_maps.json`，同表头下次直接命中（cache hit）。
- **歧义**（如两个 epoch 量级列都像 start）：不猜，报错列出前 3 候选 → `--map start=<col>` 指定后其余继续自动推断。
- **无 type 列**：回退到 name 列并告警（完整 kernel 名仍含锚点子串，如 `CausalConv1d`，切分照常）。
- 手工覆盖：`--map field=column` 可重复；`prof_csv.py/breakdown.py/layer_order.py/make_html.py/autodetect.py` 都支持。

先跑 `python -I scripts/prof_report/prof_csv.py <csv>` 看识别结果（列映射/单位/行数/core 分布/top types）。

## 1. CSV schema（ASCEND_PROFILER_OUTPUT/kernel_details.csv）

列：`Device_id, Name, Type, Accelerator Core, Start Time(us), Duration(us), Wait Time(us), Block Num, Mix Block Num, Input Shapes, ...`

| 列 | 含义 | 用法 |
|---|---|---|
| `Start Time(us)` / `Duration(us)` | task 起止（epoch us，带小数，**有尾随空白要 strip**） | 时间线 |
| `Type` | 算子类型（聚合键；op_statistic.csv 的 OP Type 同源） | 主键 |
| `Name` | 完整 kernel 名（`aclnnXxx_..._Kernel` 可看出 aclnn API） | 佐证 |
| `Accelerator Core` | 执行单元 | 见下表 |
| `Block Num` / `Mix Block Num` | 占用核数（1~48） / 混核数 | 并行度 |

**一行 = 一次 NPU task 派发，不是数学模型算子**。三种偏差必须写进报告"读表方式"：

| 关系 | 例子 | 判据 |
|---|---|---|
| 1 行 = 多逻辑算子（融合） | `DispatchFFNCombine`(dispatch+A2A+专家GEMM+combine)、`MatmulReduceScatterV2`(proj+RS)、`split_qkv_rmsnorm_mrope`(三合一)、`ChunkGatedDeltaRuleFwdHVllm`(stage1/2/3) | Core=MIX_AIC/MIX_AIV |
| 1 逻辑算子 = 多行（拆分） | 每个 collective 两行：`xxxAicpuKernel`(AI_CPU 下发/等待) + `hcom_xxx`(COMMUNICATION 搬数)，**同一次通信、耗时不可相加**；GDN chunk 核心拆 ~10 个 kernel | Core=AI_CPU vs COMMUNICATION |
| 1 行 = 多核并行 | `Block Num` 1~48 | blk 列 |

核心类型实测：`AI_CORE`(cube/GEMM)、`AI_VECTOR_CORE`(vector)、`AI_CPU`(HCCL 下发/launch)、`COMMUNICATION`(HCCL 引擎)、`MIX_AIC`/`MIX_AIV`(混核融合算子)。

**decode（aclgraph 回放）kernel 名不同**：`allgatherAicpuKernel` → `RunAicpuRpcSrvLaunchV2_allgather` 等；统计与分类要两套名兼容。

## 2. 采集（如需自己采）

```bash
# 服务带 profiler-config 启动后：
curl -X POST 127.0.0.1:7111/start_profile -H "Content-Type: application/json" -d '{}'   # 不带头=400 且 stop 无报错
# 发 1 条请求（max_tokens 小，如 8 → 1 prefill + N decode）
curl -X POST 127.0.0.1:7111/stop_profile  -H "Content-Type: application/json" -d '{}'
# 每 rank 目录解析：
python3 -c "from torch_npu.profiler.profiler import analyse; analyse('<...>_ascend_pt')"
```

注意：torch_npu 同进程第二次 dump 可能丢 Python lane（"The collected data has been lost"）；要 merge host span 的场景拿首个窗口。

## 3. 切分算法（breakdown.py / make_html.py 内置）

```text
1) 分块：按 gap > 1500us 切 chunk（MCP ssh 30s 超时的机器上用本地 Bash 后台跑）
2) chunk 分类：含 ChunkGatedDeltaRule* → prefill；含 RecurrentGatedDeltaRule → decode
3) 切步锚点：AddRmsNormBias（每层 2 个：input/post-attn）
   相位检测：min(layer类锚.start) < norms[0].start → 相位平移：
     starts = [chunk_start] + norms[1::2]   # L0 input norm 走了 _layer_norm_fwd_1pass 变体
   否则 starts = norms[0::2]
   starts = starts[:n_steps*层数]           # 关键：截断，否则最后一步尾部被切
4) 切层：window_k = [starts[k], starts[k+1])，最后一层到 chunk 末
   层类判定：窗口含 GDN_ANCHOR → linear；含 FA_ANCHOR → full
5) step 尾：每步最后一个 DispatchFFNCombine 之后 → tail（lm_head/采样）
```

**断言（失败必须先修再出数）**：

- 每 chunk 的 G/F anchor 计数 = 层数 × 完整 step 数（余数=被截断的半步，剔除并注明）；
- 层窗口对行的覆盖：每行恰好一段（`row_meta()` 的 double-coverage assert）；
- 层 kernel 和 × 层数 + tail ≈ step busy（±1% 容差）。

## 4. 常见异常

- rank 间 prefill 有 >1.5ms 层间空隙 → rank1 的 chunk 被切碎：属"同步气泡"发现，不代表脚本错；以切分干净的 rank 为基准。
- `busy > wall`：多流并发（aclgraph 计算流 + HCCL 流重叠），正常，报告要写明不能用 busy 当 TPOT。
- 尾数计数（如 0.03/inst）：step 级 prologue/尾部 kernel 落进某层窗口，量小可接受并在表里如实显示。
