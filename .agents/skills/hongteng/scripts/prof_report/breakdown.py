#!/usr/bin/env python3
"""Segment a rank's kernel timeline into engine steps and decoder layers.

Steps are found by counting NORM_ANCHOR (2 per layer, P.LAYERS layers);
phase (input-norm vs post-attn-norm first) is auto-detected from the position
of the first attention/GDN anchor relative to the first norm.

Usage: python -I breakdown.py <kernel_details.csv> [--profile <name>] [--gap-us 1500] [--out out.txt]
"""
import importlib.util
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import prof_csv  # noqa: E402

PROFILE_DIR = HERE / "profiles"
DEFAULT_SIGNATURES = [("ChunkGatedDeltaRule", "prefill"), ("RecurrentGatedDeltaRule", "decode")]


def load_profile(name):
    spec = importlib.util.spec_from_file_location("prof_profile", PROFILE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _apply_profile(argv):
    pname = argv[argv.index("--profile") + 1] if "--profile" in argv else "qwen3_5_moe_48l"
    return load_profile(pname)


P = _apply_profile(sys.argv)
GDN_ANCHOR, FA_ANCHOR, NORM_ANCHOR = P.GDN_ANCHOR, P.FA_ANCHOR, P.NORM_ANCHOR
G_LAYERS, F_LAYERS, LAYERS = P.G_LAYERS, P.F_LAYERS, P.LAYERS


def load(path):
    overrides = prof_csv.overrides_from_argv(sys.argv)
    return [(st, du, t, name)
            for st, du, t, _core, _blk, name in prof_csv.read_rows(path, overrides=overrides)]


def split_chunks(rows, gap):
    if not rows:
        return []
    chunks, cur = [], [rows[0]]
    for r in rows[1:]:
        if r[0] - (cur[-1][0] + cur[-1][1]) > gap:
            chunks.append(cur)
            cur = [r]
        else:
            cur.append(r)
    chunks.append(cur)
    return chunks


def classify(chunk, index=0, n_chunks=1):
    """chunk -> prefill|decode|other using profile CHUNK_SIGNATURES (or position fallback)."""
    sigs = getattr(P, "CHUNK_SIGNATURES", DEFAULT_SIGNATURES)
    types = {x[2] for x in chunk}
    if sigs:
        for sub, cls in sigs:
            if any(sub in t for t in types):
                return cls
        return "other"
    return "prefill" if index == 0 else "decode"


def layer_bounds(chunk):
    """Return (list of LAYERS*steps start times, n_full_steps, phase_note)."""
    norms = [x[0] for x in chunk if x[2] == NORM_ANCHOR]
    if not norms:
        return [], 0, "no norms"
    first_anchor = min((x[0] for x in chunk
                        if x[2] in (GDN_ANCHOR, FA_ANCHOR)), default=None)
    shifted = first_anchor is not None and first_anchor < norms[0]
    if shifted:
        starts = [chunk[0][0]] + norms[1::2]
        phase = f"shifted (L0 input norm not {NORM_ANCHOR})"
    else:
        starts = norms[0::2]
        phase = "aligned"
    n_steps = len(starts) // LAYERS
    return starts[: n_steps * LAYERS], n_steps, phase


def main():
    path = sys.argv[1]
    gap = 1500.0
    if "--gap-us" in sys.argv:
        gap = float(sys.argv[sys.argv.index("--gap-us") + 1])
    rows = load(path)
    if not rows:
        raise SystemExit("error: empty csv")
    print(f"kernels={len(rows)} span={(rows[-1][0]+rows[-1][1]-rows[0][0])/1e6:.3f}s gap={gap}us")

    agg = defaultdict(lambda: defaultdict(lambda: [0, 0.0, set()]))
    inst = defaultdict(int)
    step_wall = defaultdict(list)
    step_busy = defaultdict(list)
    head = defaultdict(lambda: defaultdict(lambda: [0, 0.0, set()]))
    tail = defaultdict(lambda: defaultdict(lambda: [0, 0.0, set()]))
    partial = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))

    _chunks = split_chunks(rows, gap)
    for ci, chunk in enumerate(_chunks):
        cls = classify(chunk, ci, len(_chunks))
        if cls == "other":
            continue
        starts, n_steps, phase = layer_bounds(chunk)
        g = sum(1 for x in chunk if x[2] == GDN_ANCHOR)
        f = sum(1 for x in chunk if x[2] == FA_ANCHOR)
        print(f"chunk cls={cls:8s} kernels={len(chunk):6d} G={g:3d} F={f:3d} "
              f"full_steps={n_steps} phase={phase} wall="
              f"{(chunk[-1][0]+chunk[-1][1]-chunk[0][0])/1000:.2f}ms "
              f"busy={sum(x[1] for x in chunk)/1000:.2f}ms")
        if n_steps == 0:
            continue
        for s in range(n_steps):
            lo = starts[s * LAYERS]
            hi = starts[(s + 1) * LAYERS] if (s + 1) * LAYERS < len(starts) else None
            sub = [x for x in chunk if lo <= x[0] < hi] if hi is not None else [x for x in chunk if x[0] >= lo]
            if sub:
                step_wall[cls].append((sub[-1][0] + sub[-1][1]) - lo)
                step_busy[cls].append(sum(x[1] for x in sub))
        step_bounds = []
        for s in range(n_steps):
            lo = starts[s * LAYERS]
            hi = starts[(s + 1) * LAYERS] if (s + 1) * LAYERS < len(starts) else chunk[-1][0] + chunk[-1][1]
            step_bounds.append((lo, hi))
        ends = starts[1:] + [chunk[-1][0] + chunk[-1][1]]
        for k, (lo, hi) in enumerate(zip(starts, ends)):
            if k >= n_steps * LAYERS:
                for x in chunk:
                    if lo <= x[0] < hi:
                        a = partial[cls][x[2]]
                        a[0] += 1
                        a[1] += x[1]
                continue
            if (k + 1) % LAYERS == 0:
                s = k // LAYERS
                slo, shi = step_bounds[s]
                dfc = [x[0] + x[1] for x in chunk
                       if slo <= x[0] < shi and x[2] == "DispatchFFNCombine"]
                if dfc:
                    hi = min(hi, max(dfc))
            sub = [x for x in chunk if lo <= x[0] < hi]
            lc = "linear" if any(x[2] == GDN_ANCHOR for x in sub) else "full"
            key = (cls, lc)
            inst[key] += 1
            for x in sub:
                a = agg[key][x[2]]
                a[0] += 1
                a[1] += x[1]
                if len(a[2]) < 3:
                    a[2].add(x[3][:80])
        for s, (lo, hi) in enumerate(step_bounds):
            dfc = [x[0] + x[1] for x in chunk
                   if lo <= x[0] < hi and x[2] == "DispatchFFNCombine"]
            cut = max(dfc) if dfc else lo
            for x in chunk:
                if cut <= x[0] < hi:
                    a = tail[cls][x[2]]
                    a[0] += 1
                    a[1] += x[1]
                    if len(a[2]) < 3:
                        a[2].add(x[3][:80])
        for x in chunk:
            if x[0] < starts[0]:
                a = head[cls][x[2]]
                a[0] += 1
                a[1] += x[1]
                if len(a[2]) < 3:
                    a[2].add(x[3][:80])

    out = []
    for cls in ("prefill", "decode"):
        walls = step_wall.get(cls, [])
        if not walls:
            continue
        out.append(f"\n{'='*100}\nSTEP CLASS: {cls}  (steps={len(walls)}, "
                   f"wall avg={sum(walls)/len(walls)/1000:.2f}ms, "
                   f"kernel-busy avg={sum(step_busy[cls])/len(walls)/1000:.2f}ms)\n{'='*100}")
        if tail.get(cls):
            n = len(walls)
            out.append("\n-- step tail (after last layer's MoE: final norm, lm head, sampling), per step --")
            out.append(f"{'Type':44s} {'cnt':>5s} {'tot_us':>10s} {'avg_us':>9s}")
            for t, (cn, sv, _) in sorted(tail[cls].items(), key=lambda kv: -kv[1][1]):
                out.append(f"{t[:44]:44s} {cn/n:5.2f} {sv/n:10.0f} {sv/cn:9.1f}")
        if head.get(cls):
            out.append("\n-- step head: kernels before L0 input norm (embedding/first-norm path), per step --")
            out.append(f"{'Type':44s} {'cnt':>5s} {'tot_us':>10s} {'avg_us':>9s}")
            for t, (n, s, _) in sorted(head[cls].items(), key=lambda kv: -kv[1][1]):
                out.append(f"{t[:44]:44s} {n:5d} {s:10.0f} {s/n:9.1f}")
        for lc in ("linear", "full"):
            key = (cls, lc)
            d = agg.get(key)
            if not d:
                continue
            n_inst = inst[key]
            tot = sum(sv for _, sv, _ in d.values())
            nl = G_LAYERS if lc == "linear" else F_LAYERS
            out.append(f"\n-- layer class: {lc}_attention "
                       f"(instances={n_inst} = {nl} layers x {len(walls)} steps)"
                       f"  sum(kernel us)/instance = {tot/n_inst:8.1f}us --")
            out.append(f"{'Type':44s} {'cnt/inst':>8s} {'us/inst':>9s} {'avg_us':>8s}  sample kernel name")
            for t, (n, s, names) in sorted(d.items(), key=lambda kv: -kv[1][1]):
                nm = sorted(names)[0] if names else ""
                out.append(f"{t[:44]:44s} {n/n_inst:8.2f} {s/n_inst:9.1f} {s/n:8.1f}  {nm[:66]}")
        if partial.get(cls):
            out.append("\n-- partial step tail (dropped from layer stats) --")
            for t, (n, s) in sorted(partial[cls].items(), key=lambda kv: -kv[1][1])[:10]:
                out.append(f"{t[:44]:44s} {n:5d} {s:10.0f}")

    text = "\n".join(out)
    print(text)
    if "--out" in sys.argv:
        out_path = sys.argv[sys.argv.index("--out") + 1]
        Path(out_path).write_text(text, encoding="utf-8")
        print(f"\nwritten to {out_path}")


if __name__ == "__main__":
    main()
