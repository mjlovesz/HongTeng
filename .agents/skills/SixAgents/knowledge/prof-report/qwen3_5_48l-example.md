# 实例：Qwen3.5-122B-A10B-W8A8 · TP4/EP4 · 48 层（profile=qwen3_5_moe_48l）

已验证的 48 层混合注意力 MoE 模型结构与行号段示例，供新模型对照填写 `scripts/prof_report/profiles/<name>.py`。

## 1. 采集口径

| 项 | 值 |
|---|---|
| 模型 | Qwen3.5-122B-A10B-W8A8（MoE，W8A8 dynamic，ascend quant） |
| 并行 | TP=4 + EP（TP4→EP4），单机 die12-15 |
| 开关 | flashcomm1、fused_mc2、gdn_internal_prefill_checkpoints、SP、prefix caching、async scheduling；FULL_DECODE_ONLY |
| 请求 | 单条 ~720 token，max_tokens=8 |
| 窗口 | 1 prefill step + 6 完整 decode step + 1 半步（剔除） |

## 2. 模型结构（config.json + qwen3_5.py/qwen3_next.py）

- 48 层 = 36×linear_attention(GDN) + 12×full_attention（层号 3,7,…,47；3:1 重复）
- MoE：256 experts top-8，EP4→64/rank；shared expert 1024；router=GateLinear+MoeGatingTopK
- FA 层：32 q heads（×(1+output_gate)）、2 kv heads、head_dim 256、qk-norm、mrope
- GDN 层：16 k-heads / 64 v-heads / 128 dim / conv kernel 4；chunk=64
- 层 forward 顺序（qwen3_next.py:562）：norm1 → comm AG → attn → (layer_scale) → comm RS → norm2 → MoE(already SP)

## 3. 锚点与计数（验证过）

| 锚点 | kernel | 计数关系 |
|---|---|---|
| 层起点 norm | `AddRmsNormBias` | 2/层；首层 input-norm 走 `_layer_norm_fwd_1pass` → 相位平移 |
| GDN 层类 | `CausalConv1d` | 36×step（prefill+decode 都有） |
| FA 层类 | `FusedInferAttentionScore` | 12×step |
| prefill 判定 | `ChunkGatedDeltaRuleFwdHVllm` | 36/step |
| decode 判定 | `RecurrentGatedDeltaRule` | 36/step |
| MoE 段界 | `DispatchFFNCombine` | 48×step（step 尾切分点） |

## 4. 实测层内执行序（阶段=profile TREE 的行号段）

**prefill GN 层（63 task，2,725.6us）**：
norm1[0] → 入口AG[1-2] → in_proj(qkvz/ba)[3-4] → conv前处理[5-8] → CausalConv1d[9] → gating[10] → state读[11] → q/k l2norm+布局[12-20] → KKT/求逆[21-23] → recompute_w_u[24-26] → checkpoint融合核[27-35] → ChunkFwdO+转置[36-38] → state散写/整理[39-42] → GatedNorm[43-44] → out_proj+RS(MMRS)[45] → Add[46] → norm2[47] → router[48-49] → routed MC2[50] → shared输入AG[51-52] → shared gate_up/SwiGlu/down[53-56] → shared 门控[57-58] → shared输出RS[59-60] → 残差[61-62]

**prefill FA 层（37 task，1,973.0us）**：norm1 → AG → DynamicQuant+QuantBatchMatmulV3(qkv) → KV索引准备(Slice/IndexCheck/Index) → split_qkv_rmsnorm_mrope → ScatterPaKvCache → FusedInferAttentionScore → TensorMove/Sigmoid/Mul(output gate) → MMRS(o_proj) → norm2 → MoE(同上)

**decode GN 层（36 task，1,161.3us）**：注意 graph 序把入口 AG 排在 qkvz 与 ba 之间；shared 输出 RS 在输入 AG **之前**（[25] 在 [26-27] 前）。

**decode FA 层（33 task，1,138.7us）**：第 25 行是邻层边界抖动的 AG，单独成"边界抖动"段。

## 5. 关键数字（rank0，跨层平均）

| 层类 | prefill 每层 | decode 每层 |
|---|---:|---:|
| GN 线性注意力(×36) | 2832.6 us | 1013.3 us |
| FA 全注意力(×12) | 1901.4 us | 897.5 us |

- 通信（按单次 collective 计：AG×2+RS+MMRS）：prefill 654/537us（23%/28%），decode 493/439us（**~49%**）
- MoE：DispatchFFNCombine prefill ~556us / decode ~290us
- prefill step：wall 248.8ms vs kernel busy 126.7ms（**49% 宿主/气泡**）
- decode step：wall 30.6ms vs busy 47.2ms（多流重叠）
- GN prefill 12 次 Transpose ≈250us/层；chunk 流水线合计 ≈580us/层
