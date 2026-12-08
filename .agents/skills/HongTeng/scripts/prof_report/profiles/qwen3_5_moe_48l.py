"""Model/topology profile: Qwen3.5-122B-A10B-W8A8, 48 layers, TP4/EP4.

Copy this file to support another model/topology and pass --profile <name>.
Everything below is derived from: (a) config.json, (b) the model's forward
code, (c) the measured execution order in kernel_details.csv.
"""

NAME = "qwen3_5_moe_48l"
TITLE = "Qwen3.5-122B-A10B-W8A8（TP4/EP4）"

# kernel Types that mark a layer start
GDN_ANCHOR = "CausalConv1d"
FA_ANCHOR = "FusedInferAttentionScore"
NORM_ANCHOR = "AddRmsNormBias"
# (substring, step class) used to classify gap-split chunks
CHUNK_SIGNATURES = [("ChunkGatedDeltaRule", "prefill"), ("RecurrentGatedDeltaRule", "decode")]
LAYERS = 48
# layer indices used as representative instances (one per class)
PICK = {"linear": 20, "full": 23}
# how many layers of each class in the model (for xN labels)
G_LAYERS = 36
F_LAYERS = 12

GROUPS = {
    "norm":  ("#7fa8c9", "归一化"),
    "comm":  ("#d1495b", "通信"),
    "attn":  ("#2a9d8f", "注意力 (GDN/FA)"),
    "fused": ("#e9a23b", "融合算子"),
    "moe":   ("#6a4c93", "路由 MoE"),
    "share": ("#a25cad", "共享专家"),
    "misc":  ("#8b98a5", "残差/杂项"),
}

TITLES = {
    ("prefill", "linear"): "Prefill × GN 线性注意力层（代表层 L20 · 36 层共用）",
    ("prefill", "full"): "Prefill × FA 全注意力层（代表层 L23 · 12 层共用）",
    ("decode", "linear"): "Decode × GN 线性注意力层（代表层 L20 · aclgraph 回放序）",
    ("decode", "full"): "Decode × FA 全注意力层（代表层 L23 · aclgraph 回放序）",
}


def st(label, group, *ranges):
    return (label, group, [(a, b) for a, b in ranges])


# Block = (name, group, [stage...]) ; stage = (label, group, [(a,b), ...])
TREE = {
    ("prefill", "linear"): [
        ("输入归一化", "norm", [st("norm1（add + rmsnorm 融合）", "norm", (0, 0))]),
        ("入口通信", "comm", [st("all_gather（AI_CPU 下发 + hcom 搬数）", "comm", (1, 2))]),
        ("GDN 线性注意力", "attn", [
            st("in_proj（qkvz + ba）", "attn", (3, 4)),
            st("conv 前处理（Slice/ZerosLike）", "attn", (5, 8)),
            st("CausalConv1d（conv + silu）", "attn", (9, 9)),
            st("gating（fused_gdn_gating）", "attn", (10, 10)),
            st("state 读（gather ssm）", "attn", (11, 11)),
            st("q/k l2norm + 布局转换", "attn", (12, 20)),
            st("KKT→求逆（kkt / solve_tril / merge16）", "fused", (21, 23)),
            st("recompute_w_u", "fused", (24, 26)),
            st("checkpoint 融合核（stage1/2/3）", "fused", (27, 35)),
            st("ChunkFwdO + 收尾转置", "fused", (36, 38)),
            st("state 散写 + 输出整理", "attn", (39, 42)),
            st("GatedNorm（RMSNormGated）", "attn", (43, 44)),
            st("out_proj + reduce_scatter（MMRS）", "comm", (45, 45)),
        ]),
        ("输出归一化", "norm", [st("Add + norm2", "norm", (46, 47))]),
        ("MoE（稀疏 FFN + 共享专家）", "moe", [
            st("路由（gate + topk）", "moe", (48, 49)),
            st("路由专家（DispatchFFNCombine，MC2 融合）", "fused", (50, 50)),
            st("共享专家·输入 all_gather", "comm", (51, 52)),
            st("共享专家·gate_up → SwiGlu → down", "share", (53, 56)),
            st("共享专家·输出门控（Sigmoid × Mul）", "share", (57, 58)),
            st("共享专家·输出 reduce_scatter", "comm", (59, 60)),
            st("残差累加 + 收尾", "misc", (61, 62)),
        ]),
    ],
    ("prefill", "full"): [
        ("输入归一化", "norm", [st("norm1（add + rmsnorm 融合）", "norm", (0, 0))]),
        ("入口通信", "comm", [st("all_gather", "comm", (1, 2))]),
        ("Self-Attention（FA）", "attn", [
            st("qkv 量化 GEMM（DynamicQuant + BatchMatmul）", "attn", (3, 4)),
            st("KV 分页索引准备", "attn", (5, 10)),
            st("QKV 拆分 + qk-norm + mrope", "fused", (11, 11)),
            st("写 KV cache（ScatterPaKvCache）", "attn", (12, 12)),
            st("flash attention（FusedInferAttentionScore）", "fused", (13, 13)),
            st("输出整理 + output gate", "attn", (14, 18)),
            st("o_proj + reduce_scatter（MMRS）", "comm", (19, 19)),
        ]),
        ("输出归一化", "norm", [st("Add + norm2", "norm", (20, 21))]),
        ("MoE（稀疏 FFN + 共享专家）", "moe", [
            st("路由（gate + topk）", "moe", (22, 23)),
            st("路由专家（DispatchFFNCombine，MC2 融合）", "fused", (24, 24)),
            st("共享专家·输入 all_gather", "comm", (25, 26)),
            st("共享专家·gate_up → SwiGlu → down", "share", (27, 30)),
            st("共享专家·输出门控（Sigmoid × Mul）", "share", (31, 32)),
            st("共享专家·输出 reduce_scatter", "comm", (33, 34)),
            st("残差累加 + 收尾", "misc", (35, 36)),
        ]),
    ],
    ("decode", "linear"): [
        ("输入归一化", "norm", [st("norm1", "norm", (0, 0))]),
        ("GDN 线性注意力", "attn", [
            st("in_proj_qkvz", "attn", (1, 1)),
            st("入口 all_gather（graph 序）", "comm", (2, 2)),
            st("in_proj_ba", "attn", (3, 3)),
            st("conv 前处理（Slice/ZerosLike）", "attn", (4, 7)),
            st("CausalConv1d", "attn", (8, 8)),
            st("conv 后整理", "attn", (9, 11)),
            st("gating（fused_gdn_gating）", "attn", (12, 12)),
            st("q/k l2norm", "attn", (13, 14)),
            st("递推核心（RecurrentGatedDeltaRule）", "fused", (15, 15)),
            st("输出整理 + GatedNorm", "attn", (16, 17)),
            st("out_proj + reduce_scatter（MMRS）", "comm", (18, 18)),
        ]),
        ("通信（第 2 次 AG / 邻层边界）", "comm", [st("all_gather", "comm", (19, 19))]),
        ("输出归一化", "norm", [st("Add + norm2", "norm", (20, 21))]),
        ("MoE（稀疏 FFN + 共享专家）", "moe", [
            st("路由（gate + topk）", "moe", (22, 23)),
            st("路由专家（DispatchFFNCombine，MC2 融合）", "fused", (24, 24)),
            st("共享专家·输出 reduce_scatter", "comm", (25, 25)),
            st("共享专家·输入 all_gather", "comm", (26, 27)),
            st("共享专家·gate_up → SwiGlu → down", "share", (28, 31)),
            st("共享专家·输出门控（Sigmoid × Mul）", "share", (32, 33)),
            st("残差累加 + 收尾", "misc", (34, 35)),
        ]),
    ],
    ("decode", "full"): [
        ("输入归一化", "norm", [st("norm1", "norm", (0, 0))]),
        ("入口通信", "comm", [st("all_gather", "comm", (1, 1))]),
        ("Self-Attention（FA）", "attn", [
            st("qkv 量化 GEMM", "attn", (2, 3)),
            st("KV 分页索引准备", "attn", (4, 9)),
            st("QKV 拆分 + qk-norm + mrope", "fused", (10, 10)),
            st("写 KV cache", "attn", (11, 11)),
            st("flash attention", "fused", (12, 12)),
            st("output gate", "attn", (13, 14)),
            st("o_proj + reduce_scatter（MMRS）", "comm", (15, 15)),
        ]),
        ("通信（第 2 次 AG）", "comm", [st("all_gather", "comm", (16, 16))]),
        ("输出归一化", "norm", [st("Add + norm2", "norm", (17, 18))]),
        ("MoE（稀疏 FFN + 共享专家）", "moe", [
            st("路由（gate + topk）", "moe", (19, 20)),
            st("路由专家（DispatchFFNCombine，MC2 融合）", "fused", (21, 21)),
            st("共享专家·输出 reduce_scatter", "comm", (22, 22)),
            st("共享专家·输入 all_gather", "comm", (23, 23)),
            st("共享专家·gate_up", "share", (24, 24)),
            st("边界抖动（邻层 AG）", "misc", (25, 25)),
            st("共享专家·SwiGlu → down", "share", (26, 28)),
            st("共享专家·输出门控（Sigmoid × Mul）", "share", (29, 30)),
            st("残差累加 + 收尾", "misc", (31, 32)),
        ]),
    ],
}


