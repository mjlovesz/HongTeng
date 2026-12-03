#!/usr/bin/env python3
"""生成符合 48 层混合注意力 MoE（36×GN + 12×FA）结构的示例 kernel_details.csv，用于演示和自测。"""
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = ROOT / "data" / "kernel_details.csv"

# (Type, Core, BlockNum, DurUs) — 行号段严格对应 scripts/prof_report/profiles/qwen3_5_moe_48l.py
PRE_LIN = [
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 22.5),
    ("allgatherAicpuKernel", "AI_CPU", 1, 148.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 142.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 145.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 38.0),
    ("SliceV2", "AI_VECTOR_CORE", 24, 9.2),
    ("ZerosLike", "AI_VECTOR_CORE", 16, 6.4),
    ("ConcatD", "AI_VECTOR_CORE", 24, 11.8),
    ("Transpose", "AI_VECTOR_CORE", 32, 18.5),
    ("CausalConv1d", "AI_VECTOR_CORE", 36, 54.0),
    ("FusedGdnGating", "AI_VECTOR_CORE", 32, 29.4),
    ("GatherV2", "AI_VECTOR_CORE", 24, 24.0),
    ("L2Norm", "AI_VECTOR_CORE", 32, 26.5),
    ("L2Norm", "AI_VECTOR_CORE", 32, 26.2),
    ("Transpose", "AI_VECTOR_CORE", 40, 24.8),
    ("Transpose", "AI_VECTOR_CORE", 40, 24.1),
    ("Transpose", "AI_VECTOR_CORE", 40, 23.6),
    ("Mul", "AI_VECTOR_CORE", 32, 12.0),
    ("Cast", "AI_VECTOR_CORE", 32, 11.5),
    ("Transpose", "AI_VECTOR_CORE", 40, 21.3),
    ("PadV3", "AI_VECTOR_CORE", 24, 13.4),
    ("ChunkScaledDotKkt", "MIX_AIC", 32, 68.0),
    ("SolveTril", "MIX_AIV", 32, 52.0),
    ("Merge16", "MIX_AIV", 32, 41.0),
    ("RecomputeW", "MIX_AIC", 32, 48.0),
    ("RecomputeU", "MIX_AIC", 32, 46.0),
    ("Transpose", "AI_VECTOR_CORE", 32, 19.5),
    ("ChunkGatedDeltaRuleFwdHVllm", "MIX_AIC", 40, 96.0),
    ("ChunkGatedDeltaRuleStage1", "MIX_AIC", 40, 82.0),
    ("ChunkGatedDeltaRuleStage2", "MIX_AIV", 40, 74.0),
    ("ChunkGatedDeltaRuleStage3", "MIX_AIC", 40, 86.0),
    ("Transpose", "AI_VECTOR_CORE", 32, 21.0),
    ("Transpose", "AI_VECTOR_CORE", 32, 20.5),
    ("Add", "AI_VECTOR_CORE", 32, 14.2),
    ("Mul", "AI_VECTOR_CORE", 32, 13.8),
    ("Cast", "AI_VECTOR_CORE", 32, 12.1),
    ("ChunkFwdO", "MIX_AIC", 40, 78.0),
    ("Transpose", "AI_VECTOR_CORE", 40, 22.8),
    ("Transpose", "AI_VECTOR_CORE", 40, 21.9),
    ("ScatterUpdate", "AI_VECTOR_CORE", 32, 34.0),
    ("Transpose", "AI_VECTOR_CORE", 32, 19.2),
    ("Reshape", "AI_VECTOR_CORE", 16, 7.5),
    ("Cast", "AI_VECTOR_CORE", 24, 10.6),
    ("RMSNormGated", "AI_VECTOR_CORE", 40, 31.4),
    ("Mul", "AI_VECTOR_CORE", 32, 14.0),
    ("MatmulReduceScatterV2", "MIX_AIC", 24, 168.0),
    ("Add", "AI_VECTOR_CORE", 40, 14.5),
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 22.8),
    ("MatMulV2", "AI_CORE", 24, 28.0),
    ("MoeGatingTopKSoftmaxV2", "AI_VECTOR_CORE", 24, 24.5),
    ("DispatchFFNCombine", "MIX_AIC", 48, 556.0),
    ("allgatherAicpuKernel", "AI_CPU", 1, 104.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 98.0),
    ("DynamicQuant", "AI_VECTOR_CORE", 32, 18.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 62.0),
    ("SwiGlu", "AI_VECTOR_CORE", 32, 19.5),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 54.0),
    ("Sigmoid", "AI_VECTOR_CORE", 24, 9.8),
    ("Mul", "AI_VECTOR_CORE", 24, 11.2),
    ("reducescatterAicpuKernel", "AI_CPU", 1, 96.0),
    ("hcom_reduceScatter_", "COMMUNICATION", 1, 91.0),
    ("Add", "AI_VECTOR_CORE", 40, 13.6),
    ("Cast", "AI_VECTOR_CORE", 24, 8.4),
]

PRE_FULL = [
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 22.4),
    ("allgatherAicpuKernel", "AI_CPU", 1, 136.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 131.0),
    ("DynamicQuant", "AI_VECTOR_CORE", 32, 19.2),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 152.0),
    ("SliceV2", "AI_VECTOR_CORE", 24, 8.8),
    ("IndexCheck", "AI_VECTOR_CORE", 16, 7.2),
    ("Index", "AI_VECTOR_CORE", 24, 9.5),
    ("Cast", "AI_VECTOR_CORE", 24, 8.1),
    ("Mul", "AI_VECTOR_CORE", 24, 7.9),
    ("Add", "AI_VECTOR_CORE", 24, 7.6),
    ("SplitQkvRmsnormMrope", "MIX_AIV", 40, 44.0),
    ("ScatterPaKvCache", "AI_VECTOR_CORE", 32, 34.5),
    ("FusedInferAttentionScore", "MIX_AIC", 48, 318.0),
    ("TensorMove", "AI_VECTOR_CORE", 24, 12.4),
    ("Sigmoid", "AI_VECTOR_CORE", 24, 10.8),
    ("Mul", "AI_VECTOR_CORE", 32, 13.2),
    ("Reshape", "AI_VECTOR_CORE", 16, 7.0),
    ("Cast", "AI_VECTOR_CORE", 24, 9.4),
    ("MatmulReduceScatterV2", "MIX_AIC", 24, 162.0),
    ("Add", "AI_VECTOR_CORE", 40, 14.2),
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 22.6),
    ("MatMulV2", "AI_CORE", 24, 27.8),
    ("MoeGatingTopKSoftmaxV2", "AI_VECTOR_CORE", 24, 24.0),
    ("DispatchFFNCombine", "MIX_AIC", 48, 548.0),
    ("allgatherAicpuKernel", "AI_CPU", 1, 102.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 96.0),
    ("DynamicQuant", "AI_VECTOR_CORE", 32, 17.6),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 60.5),
    ("SwiGlu", "AI_VECTOR_CORE", 32, 19.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 53.2),
    ("Sigmoid", "AI_VECTOR_CORE", 24, 9.6),
    ("Mul", "AI_VECTOR_CORE", 24, 11.0),
    ("reducescatterAicpuKernel", "AI_CPU", 1, 94.0),
    ("hcom_reduceScatter_", "COMMUNICATION", 1, 89.0),
    ("Add", "AI_VECTOR_CORE", 40, 13.4),
    ("Cast", "AI_VECTOR_CORE", 24, 8.2),
]

DEC_LIN = [
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 12.2),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 64.0),
    ("RunAicpuRpcSrvLaunchV2_allgather", "AI_CPU", 1, 118.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 22.0),
    ("SliceV2", "AI_VECTOR_CORE", 16, 5.2),
    ("ZerosLike", "AI_VECTOR_CORE", 16, 4.1),
    ("ConcatD", "AI_VECTOR_CORE", 16, 5.8),
    ("Transpose", "AI_VECTOR_CORE", 24, 7.6),
    ("CausalConv1d", "AI_VECTOR_CORE", 24, 18.4),
    ("Silu", "AI_VECTOR_CORE", 24, 6.2),
    ("SplitV", "AI_VECTOR_CORE", 24, 6.8),
    ("Reshape", "AI_VECTOR_CORE", 16, 4.4),
    ("FusedGdnGating", "AI_VECTOR_CORE", 24, 11.5),
    ("L2Norm", "AI_VECTOR_CORE", 24, 9.8),
    ("L2Norm", "AI_VECTOR_CORE", 24, 9.6),
    ("RecurrentGatedDeltaRule", "MIX_AIV", 32, 21.4),
    ("Transpose", "AI_VECTOR_CORE", 24, 8.2),
    ("RMSNormGated", "AI_VECTOR_CORE", 32, 13.6),
    ("MatmulReduceScatterV2", "MIX_AIC", 24, 112.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 108.0),
    ("Add", "AI_VECTOR_CORE", 32, 8.4),
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 12.4),
    ("MatMulV2", "AI_CORE", 16, 16.5),
    ("MoeGatingTopKSoftmaxV2", "AI_VECTOR_CORE", 16, 14.2),
    ("DispatchFFNCombine", "MIX_AIC", 48, 288.0),
    ("hcom_reduceScatter_", "COMMUNICATION", 1, 86.0),
    ("RunAicpuRpcSrvLaunchV2_allgather", "AI_CPU", 1, 82.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 79.0),
    ("DynamicQuant", "AI_VECTOR_CORE", 24, 10.2),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 34.0),
    ("SwiGlu", "AI_VECTOR_CORE", 24, 11.4),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 30.8),
    ("Sigmoid", "AI_VECTOR_CORE", 16, 5.8),
    ("Mul", "AI_VECTOR_CORE", 16, 6.6),
    ("Add", "AI_VECTOR_CORE", 32, 8.2),
    ("Cast", "AI_VECTOR_CORE", 16, 5.1),
]

DEC_FULL = [
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 12.0),
    ("RunAicpuRpcSrvLaunchV2_allgather", "AI_CPU", 1, 114.0),
    ("DynamicQuant", "AI_VECTOR_CORE", 24, 11.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 68.0),
    ("SliceV2", "AI_VECTOR_CORE", 16, 5.0),
    ("IndexCheck", "AI_VECTOR_CORE", 16, 4.4),
    ("Index", "AI_VECTOR_CORE", 16, 5.6),
    ("Cast", "AI_VECTOR_CORE", 16, 4.8),
    ("Mul", "AI_VECTOR_CORE", 16, 4.7),
    ("Add", "AI_VECTOR_CORE", 16, 4.5),
    ("SplitQkvRmsnormMrope", "MIX_AIV", 32, 22.0),
    ("ScatterPaKvCache", "AI_VECTOR_CORE", 24, 16.5),
    ("FusedInferAttentionScore", "MIX_AIC", 48, 32.5),
    ("Sigmoid", "AI_VECTOR_CORE", 16, 6.4),
    ("Mul", "AI_VECTOR_CORE", 24, 7.8),
    ("MatmulReduceScatterV2", "MIX_AIC", 24, 108.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 104.0),
    ("Add", "AI_VECTOR_CORE", 32, 8.2),
    ("AddRmsNormBias", "AI_VECTOR_CORE", 48, 12.2),
    ("MatMulV2", "AI_CORE", 16, 16.2),
    ("MoeGatingTopKSoftmaxV2", "AI_VECTOR_CORE", 16, 13.8),
    ("DispatchFFNCombine", "MIX_AIC", 48, 282.0),
    ("hcom_reduceScatter_", "COMMUNICATION", 1, 84.0),
    ("hcom_allGather_", "COMMUNICATION", 1, 78.0),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 33.5),
    ("RunAicpuRpcSrvLaunchV2_allgather", "AI_CPU", 1, 18.0),
    ("SwiGlu", "AI_VECTOR_CORE", 24, 11.2),
    ("DynamicQuant", "AI_VECTOR_CORE", 24, 9.8),
    ("QuantBatchMatmulV3", "AI_CORE", 24, 30.2),
    ("Sigmoid", "AI_VECTOR_CORE", 16, 5.6),
    ("Mul", "AI_VECTOR_CORE", 16, 6.4),
    ("Add", "AI_VECTOR_CORE", 32, 8.0),
    ("Cast", "AI_VECTOR_CORE", 16, 5.0),
]


def main():
    assert (len(PRE_LIN), len(PRE_FULL), len(DEC_LIN), len(DEC_FULL)) == (63, 37, 36, 33)
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    t = 1764680000000000.0

    def emit_step(is_prefill, step_idx):
        nonlocal t
        for layer in range(48):
            is_full = (layer % 4 == 3)
            seq = (PRE_FULL if is_full else PRE_LIN) if is_prefill else (DEC_FULL if is_full else DEC_LIN)
            scale = 1.35 if (is_prefill and layer == 21) else (0.97 + 0.06 * ((layer * 7 + step_idx) % 5) / 4.0)
            for op_type, core, blk, dur in seq:
                d = round(dur * scale, 2)
                rows.append({
                    "Device_id": "0",
                    "Name": f"aclnn{op_type}_L{layer}_S{step_idx}",
                    "Type": op_type,
                    "Accelerator Core": core,
                    "Start Time(us)": f"{t:.2f}",
                    "Duration(us)": f"{d:.2f}",
                    "Block Num": str(blk),
                })
                if is_prefill:
                    t += d + 12.0
                else:
                    t += d * (0.68 if core in ("COMMUNICATION", "AI_CPU") else 0.92)
        for op_type, core, blk, dur in [("RmsNorm", "AI_VECTOR_CORE", 32, 18.0),
                                        ("MatMulV2", "AI_CORE", 48, 220.0),
                                        ("TopK", "AI_VECTOR_CORE", 24, 35.0)]:
            rows.append({
                "Device_id": "0",
                "Name": f"aclnn{op_type}_tail_S{step_idx}",
                "Type": op_type,
                "Accelerator Core": core,
                "Start Time(us)": f"{t:.2f}",
                "Duration(us)": f"{dur:.2f}",
                "Block Num": str(blk),
            })
            t += dur + 4.0

    emit_step(True, 0)
    t += 8500.0
    emit_step(False, 1)
    t += 600.0
    emit_step(False, 2)

    with open(CSV_PATH, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["Device_id", "Name", "Type", "Accelerator Core",
                                           "Start Time(us)", "Duration(us)", "Block Num"])
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {CSV_PATH}: {len(rows)} rows")


if __name__ == "__main__":
    main()
