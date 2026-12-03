#!/usr/bin/env python3
"""Dump the execution-ordered kernel sequence of one representative layer
instance per (step class, layer class).

Usage: python -I layer_order.py <kernel_details.csv> [--gap-us 1500]
"""
import csv
import sys
from collections import defaultdict

import importlib.util
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import prof_csv  # tolerant column/unit resolution

HERE = Path(__file__).resolve().parent
PROFILE_DIR = HERE / "profiles"


def load_profile(name):
    spec = importlib.util.spec_from_file_location("prof_profile", PROFILE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _apply_profile(namespace):
    argv = namespace["sys"].argv
    pname = argv[argv.index("--profile") + 1] if "--profile" in argv else "qwen3_5_moe_48l"
    return load_profile(pname)

P = _apply_profile(vars())
GDN_ANCHOR, FA_ANCHOR, NORM_ANCHOR = P.GDN_ANCHOR, P.FA_ANCHOR, P.NORM_ANCHOR
LAYERS, PICK = P.LAYERS, dict(P.PICK)  # layer indices (20 -> GN, 23 -> FA)


def load(path):
    return prof_csv.read_rows(path, overrides=prof_csv.overrides_from_argv(sys.argv))


def split_chunks(rows, gap):
    chunks, cur = [], [rows[0]]
    for r in rows[1:]:
        if r[0] - (cur[-1][0] + cur[-1][1]) > gap:
            chunks.append(cur)
            cur = [r]
        else:
            cur.append(r)
    chunks.append(cur)
    return chunks


DEFAULT_SIGNATURES = [("ChunkGatedDeltaRule", "prefill"), ("RecurrentGatedDeltaRule", "decode")]


def classify(chunk, index=0, n_chunks=1):
    """chunk -> prefill|decode|other.

    Signatures come from profile CHUNK_SIGNATURES; an empty list means the
    model has no known signatures, so fall back to position (first chunk =
    prefill, rest decode) — refine this in the profile for mixed captures.
    """
    sigs = getattr(P, "CHUNK_SIGNATURES", DEFAULT_SIGNATURES)
    types = {x[2] for x in chunk}
    if sigs:
        for sub, cls in sigs:
            if any(sub in t for t in types):
                return cls
        return "other"
    return "prefill" if index == 0 else "decode"


def starts_of(chunk):
    norms = [x[0] for x in chunk if x[2] == NORM_ANCHOR]
    first = min((x[0] for x in chunk if x[2] in (GDN_ANCHOR, FA_ANCHOR)), default=None)
    if first is not None and first < norms[0]:
        return [chunk[0][0]] + norms[1::2]
    return norms[0::2]


def dump(seq, title, md=False):
    if md:
        print(f"\n**{title}**（wall={ (seq[-1][0]+seq[-1][1]-seq[0][0])/1000:.3f} ms，kernel 和 = {sum(x[1] for x in seq):.1f} us）\n")
        print("| # | 算子（kernel Type） | 核 | blk | dur_us | cum_us |")
        print("|---:|---|---|---:|---:|---:|")
        cum = 0.0
        for i, x in enumerate(seq):
            cum += x[1]
            print(f"| {i} | `{x[2]}` | {x[3]} | {x[4]} | {x[1]:.2f} | {cum:.1f} |")
        return
    print(f"\n{'='*104}\n{title}   (execution order, one row per device task)\n{'='*104}")
    print(f"{'#':>3s} {'Type':38s} {'Core':16s} {'blk':>3s} {'dur_us':>8s} {'cum_us':>8s}")
    cum = 0.0
    for i, x in enumerate(seq):
        cum += x[1]
        print(f"{i:3d} {x[2][:38]:38s} {x[3][:16]:16s} {x[4]:>3s} {x[1]:8.2f} {cum:8.1f}")


def main():
    rows = load(sys.argv[1])
    gap = 1500.0
    if "--gap-us" in sys.argv:
        gap = float(sys.argv[sys.argv.index("--gap-us") + 1])
    done = set()
    _chunks = split_chunks(rows, gap)
    for ci, chunk in enumerate(_chunks):
        cls = classify(chunk, ci, len(_chunks))
        if cls == "other":
            continue
        st = starts_of(chunk)
        n_steps = len(st) // LAYERS
        for s in range(n_steps):
            base = s * LAYERS
            for lc, idx in PICK.items():
                if (cls, lc) in done or base + idx + 1 >= len(st):
                    continue
                lo = st[base + idx]
                hi = st[base + idx + 1] if base + idx + 1 < len(st) else chunk[-1][0] + chunk[-1][1]
                seq = [x for x in chunk if lo <= x[0] < hi]
                if not seq:
                    continue
                got_gdn = any(x[2] == GDN_ANCHOR for x in seq)
                got_fa = any(x[2] == FA_ANCHOR for x in seq)
                lc_real = "linear" if got_gdn else "full"
                if lc_real != lc:
                    continue
                dump(seq, f"[{cls}] layer={idx} class={lc_real}", md="--md" in sys.argv)
                done.add((cls, lc))


if __name__ == "__main__":
    main()
