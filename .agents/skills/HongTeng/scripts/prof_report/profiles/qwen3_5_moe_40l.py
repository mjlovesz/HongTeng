"""Model profile: Qwen3.6-35B-A3B-w8a8 (Qwen3_5MoeForConditionalGeneration), 40 layers, TP4 + EP, 4 die.

Derived from (a) model_src/config.json, (b) qwen3_5.py / qwen3_next.py / qwen3_5_mtp.py forward code,
(c) the measured execution order of exp-base-v2 prof_single kernel_details (rank0/tp0, cc1). See
exps/exp-base-v2/prof/prof_tp4cc1/RESULT.md.

Topology: TP=4 + enable_expert_parallel (EP over 4 ranks), max-num-batched-tokens 16384, chunked prefill,
cudagraph FULL_DECODE_ONLY. TP4 adds row-parallel allReduce per Linear, allGather of routing metadata /
shared-expert input, and EP dispatch/combine; there is no SP and no MC2 DispatchFFNCombine.

Layer types (config.json layer_types, full_attention_interval=4):
  40 layers = 30 x linear_attention (GDN) + 10 x full_attention at indices 3,7,11,...,39.
All 40 layers are sparse MoE (256 routed experts, top-8, moe_intermediate 512) + shared expert (512).

Step model measured by anchors: 8 requests x (2 prefill chunks + 127 decode steps) = 1,032 steps
(16 prefill + 1,016 decode). ChunkGatedDeltaRuleFwd 480 = 30x16; RecurrentGatedDeltaRule 30,480 = 30x1,016;
FusedInferAttentionScore 10,320 = 10x1,032; AddRmsNorm 82,560 = 80x1,032.

NORM_ANCHOR note: per layer there are exactly two layer-level norms, but Type differs:
  linear layers: input + post both AddRmsNormBias; full layers: input AddRmsNormDynamicQuant, post AddRmsNormBias.
The _NormAnchor subclass makes `Type == NORM_ANCHOR` true for both, so there are exactly 2 anchors/layer in
(input, post) order and layer_order's norms[0::2] slicing yields 40 layer windows.
"""

NAME = "qwen3_5_moe_40l"
TITLE = "Qwen3.6-35B-A3B-w8a8（TP4+EP，40 层混合注意力 MoE）"

GDN_ANCHOR = "CausalConv1d"
FA_ANCHOR = "FusedInferAttentionScore"


class _NormAnchor(str):
    """Equality matches both AddRmsNormBias and AddRmsNormDynamicQuant (2 anchors/layer)."""

    def __eq__(self, other):
        return other in ("AddRmsNormBias", "AddRmsNormDynamicQuant")

    def __hash__(self):
        return hash("AddRmsNorm")


NORM_ANCHOR = _NormAnchor("AddRmsNormBias")

CHUNK_SIGNATURES = [("ChunkGatedDeltaRule", "prefill"), ("RecurrentGatedDeltaRule", "decode")]
LAYERS = 40
PICK = {"linear": 20, "full": 23}
G_LAYERS = 30
F_LAYERS = 10

GROUPS = {
    "norm":  ("#7fa8c9", "归一化"),
    "comm":  ("#d1495b", "TP/EP 通信"),
    "attn":  ("#2a9d8f", "注意力 (GDN/FA)"),
    "fused": ("#e9a23b", "融合算子"),
    "moe":   ("#6a4c93", "路由/EP 分发"),
    "share": ("#a25cad", "共享专家"),
    "misc":  ("#8b98a5", "残差/杂项"),
}

TITLES = {
    ("prefill", "linear"): "Prefill × GDN 线性注意力层（代表层 L20 · 30 层共用 · TP4+EP）",
    ("prefill", "full"): "Prefill × FA 全注意力层（代表层 L23 · 10 层共用 · TP4+EP）",
    ("decode", "linear"): "Decode × GDN 线性注意力层（代表层 L20 · aclgraph 回放序 · TP4+EP）",
    ("decode", "full"): "Decode × FA 全注意力层（代表层 L23 · aclgraph 回放序 · TP4+EP）",
}


def st(label, group, *ranges):
    return (label, group, [(a, b) for a, b in ranges])


TREE = {
    ("prefill", "linear"): [
        ("输入归一化", "norm", [st("norm1（AddRmsNormBias）", "norm", (0, 0))]),
        ("GDN 线性注意力", "attn", [
            st("in_proj（qkvz + ba）", "attn", (1, 2)),
            st("conv 前处理（Slice/ZerosLike）", "attn", (3, 6)),
            st("CausalConv1d（conv + silu）", "attn", (7, 7)),
            st("in_proj 输出 allReduce（AI_CPU 下发，TP4）", "comm", (8, 8)),
            st("gating（fused_gdn_gating）", "attn", (9, 9)),
            st("state 读（gather ssm）", "attn", (10, 10)),
            st("q/k l2norm + 布局转换", "attn", (11, 21)),
            st("ChunkGatedDeltaRuleFwd（chunk 核心）", "fused", (22, 22)),
            st("chunk 收尾 + state 散写", "attn", (23, 28)),
            st("GDN 门控归一（1pass rmsnorm）", "norm", (29, 29)),
            st("out_proj（MatMulV2）", "attn", (30, 30)),
            st("out_proj allReduce（TP4）", "comm", (31, 31)),
            st("残差 Add", "misc", (32, 32)),
        ]),
        ("输出归一化", "norm", [st("AddRmsNormBias（post-attn）", "norm", (33, 33))]),
        ("MoE 路由 + EP 分发", "moe", [
            st("router gate（MatMulV3）", "moe", (34, 34)),
            st("MoeGatingTopK（top-8）", "moe", (35, 35)),
            st("MemSet + HistogramV2", "moe", (36, 37)),
            st("路由元数据 allGather（Cast/ReduceSum）", "comm", (38, 41)),
            st("路由直方图整理（Slice/ReduceSum）", "moe", (42, 50)),
            st("RepeatInterleave + MoeTokenPermute + DynamicQuant", "moe", (51, 53)),
            st("alltoallv 分发（EP，4 行）", "comm", (54, 57)),
            st("MoeInitRoutingV3 + Cumsum（AI_CPU）", "moe", (58, 59)),
        ]),
        ("路由专家 GEMM", "fused", [
            st("专家 gate_up + SwiGLU（GroupedMatmulSwigluQuant）", "fused", (60, 60)),
            st("专家 down（GroupedMatmul）", "fused", (61, 61)),
            st("MoeTokenUnpermute", "moe", (62, 62)),
            st("alltoallv 回收（EP，2 行）", "comm", (63, 64)),
        ]),
        ("EP 回收 + 共享专家输入", "comm", [
            st("allgatherAicpu / allreduceAicpu 下发", "comm", (65, 66)),
            st("Cast + MoeTokenUnpermute", "moe", (67, 68)),
            st("共享专家输入 allGather", "comm", (69, 69)),
            st("TensorMove×4（共享输入搬移）", "comm", (70, 73)),
        ]),
        ("共享专家", "share", [
            st("gate_up（MatMulV2）", "share", (74, 74)),
            st("SwiGlu", "share", (75, 75)),
            st("down（MatMulV2）", "share", (76, 76)),
            st("shared gate + Sigmoid × Mul", "share", (77, 79)),
            st("shared down allReduce（TP4）", "comm", (80, 80)),
        ]),
        ("残差累加", "misc", [st("ForeachAddList + Add", "misc", (81, 82))]),
    ],
    ("prefill", "full"): [
        ("输入归一化", "norm", [st("norm1（AddRmsNorm + DynamicQuant）", "norm", (0, 0))]),
        ("Self-Attention（FA）", "attn", [
            st("qkv 量化 GEMM（QuantBatchMatmulV3）", "attn", (1, 1)),
            st("KV 分页索引准备（Slice/IndexCheck/Index/Add）", "attn", (2, 7)),
            st("QKV 拆分 + qk-norm + mrope", "fused", (8, 8)),
            st("写 KV cache（ScatterPaKvCache）", "attn", (9, 9)),
            st("flash attention（FusedInferAttentionScore）", "fused", (10, 10)),
            st("输出整理（TensorMove）", "attn", (11, 12)),
            st("output gate（Sigmoid × Mul）", "attn", (13, 14)),
            st("o_proj（MatMulV2）", "attn", (15, 15)),
            st("o_proj allReduce（TP4）", "comm", (16, 16)),
            st("残差 Add", "misc", (17, 17)),
        ]),
        ("输出归一化", "norm", [st("AddRmsNormBias（post-attn）", "norm", (18, 18))]),
        ("MoE 路由 + EP 分发", "moe", [
            st("router gate（MatMulV3）", "moe", (19, 19)),
            st("MoeGatingTopK（top-8）", "moe", (20, 20)),
            st("MemSet + HistogramV2", "moe", (21, 22)),
            st("路由元数据 allGather（Cast/ReduceSum）", "comm", (23, 26)),
            st("路由直方图整理（Slice/ReduceSum）", "moe", (27, 35)),
            st("RepeatInterleave + MoeTokenPermute + DynamicQuant", "moe", (36, 38)),
            st("alltoallv 分发（EP，4 行）", "comm", (39, 42)),
            st("MoeInitRoutingV3 + Cumsum（AI_CPU）", "moe", (43, 44)),
        ]),
        ("路由专家 GEMM", "fused", [
            st("专家 gate_up + SwiGLU（GroupedMatmulSwigluQuant）", "fused", (45, 45)),
            st("专家 down（GroupedMatmul）", "fused", (46, 46)),
            st("MoeTokenUnpermute", "moe", (47, 47)),
            st("alltoallv 回收（EP，2 行）", "comm", (48, 49)),
        ]),
        ("EP 回收 + 共享专家输入", "comm", [
            st("allgatherAicpu / allreduceAicpu 下发", "comm", (50, 51)),
            st("Cast + MoeTokenUnpermute", "moe", (52, 53)),
            st("共享专家输入 allGather", "comm", (54, 54)),
            st("TensorMove×4（共享输入搬移）", "comm", (55, 58)),
        ]),
        ("共享专家", "share", [
            st("gate_up（MatMulV2）", "share", (59, 59)),
            st("SwiGlu", "share", (60, 60)),
            st("down（MatMulV2）", "share", (61, 61)),
            st("shared gate + Sigmoid × Mul", "share", (62, 64)),
            st("shared down allReduce（TP4）", "comm", (65, 65)),
        ]),
        ("残差累加", "misc", [st("ForeachAddList + Add", "misc", (66, 67))]),
    ],
    ("decode", "linear"): [
        ("输入归一化", "norm", [st("norm1（AddRmsNormBias）", "norm", (0, 0))]),
        ("GDN 线性注意力", "attn", [
            st("in_proj_qkvz / in_proj_ba（MatMulV2）", "attn", (1, 2)),
            st("conv 前处理（ZerosLike）", "attn", (3, 3)),
            st("CausalConv1d（conv + silu）", "attn", (4, 4)),
            st("gating（fused_gdn_gating）", "attn", (5, 5)),
            st("q/k l2norm", "attn", (6, 7)),
            st("RecurrentGatedDeltaRule（递推核心）", "fused", (8, 8)),
            st("GDN 门控归一（1pass rmsnorm）", "norm", (9, 9)),
            st("out_proj（MatMulV2）", "attn", (10, 10)),
            st("out_proj allReduce（TP4，2 行）", "comm", (11, 12)),
            st("残差 Add", "misc", (13, 13)),
        ]),
        ("输出归一化", "norm", [st("AddRmsNormBias（post-attn）", "norm", (14, 14))]),
        ("MoE 路由 + EP 分发", "moe", [
            st("router gate（MatMulV3）", "moe", (15, 15)),
            st("MemSet / PadV3 ×2（EP 对齐）", "moe", (16, 19)),
            st("MoeGatingTopK（top-8）", "moe", (20, 20)),
            st("EP dispatch（MoeDistributeDispatchV2）", "comm", (21, 21)),
        ]),
        ("路由专家 GEMM", "fused", [
            st("专家 gate_up + SwiGLU（GroupedMatmulSwigluQuant）", "fused", (22, 22)),
            st("专家 down（GroupedMatmul）", "fused", (23, 23)),
            st("EP combine（MoeDistributeCombineV2）", "comm", (24, 24)),
        ]),
        ("EP 回收 + 共享专家输入", "comm", [
            st("共享专家输入 allGather（2 行）", "comm", (25, 26)),
        ]),
        ("共享专家", "share", [
            st("gate_up（MatMulV2）", "share", (27, 27)),
            st("SwiGlu", "share", (28, 28)),
            st("down（MatMulV2）", "share", (29, 29)),
            st("shared gate + Sigmoid × Mul", "share", (30, 32)),
            st("shared down allReduce（TP4，2 行）", "comm", (33, 34)),
        ]),
        ("残差累加", "misc", [st("ForeachAddList + Add", "misc", (35, 36))]),
    ],
    ("decode", "full"): [
        ("输入归一化", "norm", [st("norm1（AddRmsNorm + DynamicQuant）", "norm", (0, 0))]),
        ("Self-Attention（FA）", "attn", [
            st("qkv 量化 GEMM（QuantBatchMatmulV3）", "attn", (1, 1)),
            st("KV 分页索引准备（Slice/IndexCheck/Index/Add）", "attn", (2, 7)),
            st("QKV 拆分 + qk-norm + mrope", "fused", (8, 8)),
            st("写 KV cache（ScatterPaKvCache）", "attn", (9, 9)),
            st("flash attention（FusedInferAttentionScore）", "fused", (10, 10)),
            st("output gate（Sigmoid × Mul）", "attn", (11, 12)),
            st("o_proj（MatMulV2）", "attn", (13, 13)),
            st("o_proj allReduce（TP4，2 行）", "comm", (14, 15)),
            st("残差 Add", "misc", (16, 16)),
        ]),
        ("输出归一化", "norm", [st("AddRmsNormBias（post-attn）", "norm", (17, 17))]),
        ("MoE 路由 + EP 分发", "moe", [
            st("router gate（MatMulV3）", "moe", (18, 18)),
            st("MemSet / PadV3 ×2（EP 对齐）", "moe", (19, 22)),
            st("MoeGatingTopK（top-8）", "moe", (23, 23)),
            st("EP dispatch（MoeDistributeDispatchV2）", "comm", (24, 24)),
        ]),
        ("路由专家 GEMM", "fused", [
            st("专家 gate_up + SwiGLU（GroupedMatmulSwigluQuant）", "fused", (25, 25)),
            st("专家 down（GroupedMatmul）", "fused", (26, 26)),
            st("EP combine（MoeDistributeCombineV2）", "comm", (27, 27)),
        ]),
        ("EP 回收 + 共享专家输入", "comm", [
            st("共享专家输入 allGather（2 行）", "comm", (28, 29)),
        ]),
        ("共享专家", "share", [
            st("gate_up（MatMulV2）", "share", (30, 30)),
            st("SwiGlu", "share", (31, 31)),
            st("down（MatMulV2）", "share", (32, 32)),
            st("shared gate + Sigmoid × Mul", "share", (33, 35)),
            st("shared down allReduce（TP4，2 行）", "comm", (36, 37)),
        ]),
        ("残差累加", "misc", [st("ForeachAddList + Add", "misc", (38, 39))]),
    ],
}
