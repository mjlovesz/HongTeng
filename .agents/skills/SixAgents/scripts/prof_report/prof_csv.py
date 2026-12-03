"""Tolerant, self-healing reader for Ascend profiler kernel/op CSV exports.

Resolution order per canonical field:
  1. exact alias match (normalised: lower, strip spaces/units)
  2. learned mapping cache (keyed by header signature) written by earlier runs
  3. inference from data shape (numeric magnitude / cardinality / value tokens)

If a REQUIRED field cannot be resolved unambiguously, the error prints every
column's profile and the best candidates, so the agent can either pass
`--map start=<col> dur=<col> type=<col>` or add an alias.

Canonical output row (6-tuple, sorted by start):
    (start_us, dur_us, type, core, blk, name)

CLI:
  python -I prof_csv.py <file.csv>            # recognise + print column report
  python -I prof_csv.py <file.csv> --map start=X --map type=Y
"""
import csv
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "column_maps.json"

ALIASES = {
    "start": ["Start Time(us)", "Task Start Time(us)", "Start Time(ns)", "Task Start Time(ns)",
              "Start Time", "Task Start Time", "Timestamp", "Task Start"],
    "dur": ["Duration(us)", "Task Duration(us)", "Duration(ns)", "Task Duration(ns)",
            "Duration", "Task Duration", "Task Time(us)", "Task Time"],
    "type": ["Type", "OP Type", "Op Type", "Operator Type", "Kernel Type"],
    "name": ["Name", "OP Name", "Op Name", "Kernel Name", "Task Name"],
    "core": ["Accelerator Core", "Core Type", "Core", "Device Type"],
    "blk": ["Block Num", "Block Dim", "BlockDim"],
}
REQUIRED = ("start", "dur", "type")
KNOWN_CORES = {"AI_CORE", "AI_VECTOR_CORE", "AI_CPU", "COMMUNICATION", "MIX_AIC", "MIX_AIV",
               "AIC", "AIV", "AICPU"}


def _norm(key):
    return "".join(ch for ch in str(key).strip().lower() if ch.isalnum())


def resolve_by_alias(fieldnames):
    lut = {}
    for k in fieldnames or []:
        lut.setdefault(_norm(k), k)
    out = {}
    for field, cands in ALIASES.items():
        for cand in cands:
            hit = lut.get(_norm(cand))
            if hit is not None:
                out[field] = hit
                break
    return out


# --------------------------------------------------------------------------
# data-shape profiling / inference
# --------------------------------------------------------------------------
def _profile_col(fieldnames, sample, col):
    vals = [r.get(col) for r in sample if r.get(col) not in (None, "")]
    nums = []
    for v in vals:
        try:
            nums.append(float(str(v).strip()))
        except ValueError:
            pass
    strs = [str(v).strip() for v in vals]
    distinct = len(set(strs))
    ints = sum(1 for v in nums if float(v).is_integer())
    mean_len = (sum(len(s) for s in strs) / len(strs)) if strs else 0.0
    prof = {"col": col, "n": len(vals), "numeric_ratio": len(nums) / len(vals) if vals else 0.0,
            "int_ratio": (ints / len(nums)) if nums else 0.0,
            "mean_len": mean_len,
            "nums": sorted(nums), "distinct": distinct,
            "repeat": (len(vals) / distinct) if distinct else 0.0,
            "sample": strs[:4]}
    return prof


IDENT_RE = {"re": __import__("re")}


def _ident_frac(prof):
    rx = IDENT_RE["re"].compile(r"^[A-Za-z][A-Za-z0-9_.:/-]*$")
    vals = [str(v) for v in prof.get("distinct_vals", [])]
    if not vals:
        return 0.0
    hit = sum(1 for v in vals if rx.match(v))
    return hit / len(vals)


def infer_mapping(fieldnames, sample_rows, already):
    """Infer canonical field -> column from data shape. Returns (mapping, notes).

    Resolution order matters: core(strong token evidence) -> start(magnitude) ->
    dur(small positive median) -> type(identifier-like, moderate cardinality) ->
    name(high cardinality) -> blk(small ints incl. >32 values).
    """
    need = [f for f in ALIASES if f not in already]
    if not need or not sample_rows:
        return {}, []
    profs = {}
    for c in fieldnames:
        if c in already.values():
            continue
        pr = _profile_col(fieldnames, sample_rows, c)
        seen = []
        for r in sample_rows:
            v = str(r.get(c) or "").strip()
            if v not in seen:
                seen.append(v)
            if len(seen) >= 200:
                break
        pr["distinct_vals"] = seen
        profs[c] = pr
    free = dict(profs)
    mapping, notes = dict(already), []  # seed with aliases/overrides so scorers see them

    def take(col):
        free.pop(col, None)
        return col

    def best(field, score_fn, require=0.0):
        scored = [(score_fn(pr), c, pr) for c, pr in free.items()]
        scored = [s for s in scored if s[0] > require]
        scored.sort(key=lambda s: -s[0])
        notes.append((field, [(round(s, 2), c) for s, c, _ in scored[:3]]))
        return scored

    def choose(field, score_fn, require=0.0, ambiguity=0.0):
        scored = best(field, score_fn, require)
        if not scored:
            return
        top, col, pr = scored[0]
        if len(scored) > 1 and ambiguity > 0 and top - scored[1][0] < ambiguity * top:
            mapping[field] = None  # ambiguous -> surfaced in the error report
            return
        mapping[field] = take(col)

    def s_core(pr):
        if pr["numeric_ratio"] > 0.2 or not pr["distinct_vals"]:
            return 0.0
        frac = sum(1 for v in pr["distinct_vals"] if v.upper() in KNOWN_CORES) / len(pr["distinct_vals"])
        return 1000 * frac if frac >= 0.5 else 0.0

    def s_start(pr):
        if pr["numeric_ratio"] < 0.95 or not pr["nums"]:
            return 0.0
        med = pr["nums"][len(pr["nums"]) // 2]
        return med if med >= 1e8 else 0.0

    def s_dur(pr):
        """Durations must fit between consecutive sorted starts; wait time often does not."""
        if pr["numeric_ratio"] < 0.95 or not pr["nums"] or "start" not in mapping or not mapping["start"]:
            return 0.0
        col_s, col_d = mapping["start"], pr["col"]
        try:
            pairs = sorted((float(str(r[col_s]).strip()), float(str(r[col_d]).strip()))
                           for r in sample_rows
                           if str(r.get(col_s, "")).strip() and str(r.get(col_d, "")).strip())
        except ValueError:
            return 0.0
        if len(pairs) < 3:
            return 0.0
        ok = tot = 0
        for (s0, d0), (s1, _d1) in zip(pairs, pairs[1:]):
            gap = s1 - s0
            if gap <= 0:
                continue
            tot += 1
            if 0 <= d0 <= gap * 1.5:
                ok += 1
        if tot == 0:
            return 0.0
        frac = ok / tot
        med = pr["nums"][len(pr["nums"]) // 2]
        if med <= 0 or med > 1e7 or pr["distinct"] <= 20:
            return 0.0  # constants / tiny-cardinality columns are never durations
        # durations are fractional; block/wait-ish integer columns get penalised
        penalty = 1.0 - 0.6 * pr.get("int_ratio", 0.0)
        # positive correlation with the start gap is the strongest positive signal
        try:
            xs = [s1 - s0 for (s0, _), (s1, _) in zip(pairs, pairs[1:])]
            ys = [d0 for (_s, d0), _ in zip(pairs, pairs[1:])]
            n = len(xs)
            mx = sum(xs) / n
            my = sum(ys) / n
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / n
            sx = (sum((x - mx) ** 2 for x in xs) / n) ** 0.5
            sy = (sum((y - my) ** 2 for y in ys) / n) ** 0.5
            corr = cov / (sx * sy) if sx > 0 and sy > 0 else 0.0
        except ZeroDivisionError:
            corr = 0.0
        return frac * 1000 * penalty + 200 * max(corr, 0.0)

    def s_type(pr):
        if pr["numeric_ratio"] > 0.2 or not (2 <= pr["distinct"] <= 500):
            return 0.0
        if pr["repeat"] < 3:
            return 0.0
        frac = _ident_frac(pr)
        if frac < 0.5:  # must look like op-type tokens, not formats like "ND;ND"
            return 0.0
        # op-type tokens are short ("Fill", "MatMulV2"); kernel names are long aclnn strings
        return 1000 * frac - 5.0 * pr.get("mean_len", 0.0)

    def s_name(pr):
        if pr["numeric_ratio"] > 0.2 or pr["distinct"] < 5:
            return 0.0
        return min(pr.get("mean_len", 0.0), 80.0) + min(pr["distinct"], 5000) / 1000.0

    def s_blk(pr):
        if pr["numeric_ratio"] < 0.9 or not pr["nums"]:
            return 0.0
        if pr.get("int_ratio", 0.0) < 0.95:  # block counts are integers; wait/duration floats
            return 0.0
        mx = pr["nums"][-1]
        if not (32 <= mx <= 256):
            return 0.0
        return mx + pr["distinct"]

    if "core" not in already:
        choose("core", s_core)
    if "start" not in already:
        choose("start", s_start, ambiguity=0.10)
    if "dur" not in already and "dur" not in mapping:
        choose("dur", s_dur)
    if "type" not in already and "type" not in mapping:
        choose("type", s_type)
    if "name" not in already:
        choose("name", s_name)
    if "blk" not in already:
        choose("blk", s_blk)
    # last-resort self-heal: no type column at all -> use the name column.
    # Full kernel names still contain the anchor substrings (e.g. "CausalConv1d"),
    # so segmentation keeps working; callers see a loud warning.
    if not mapping.get("type") and mapping.get("name"):
        mapping["type"] = mapping["name"]
        notes.append(("type", [("fallback->name", mapping["name"])]))
    return mapping, notes


# --------------------------------------------------------------------------
# cache + resolution
# --------------------------------------------------------------------------
def _sig(fieldnames):
    return hashlib.sha1("|".join(fieldnames or []).encode()).hexdigest()[:16]


def _cache_load(sig):
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        return data.get(sig)
    except Exception:
        return None


def _cache_save(sig, mapping):
    try:
        data = {}
        if CACHE.exists():
            data = json.loads(CACHE.read_text(encoding="utf-8"))
        data[sig] = mapping
        CACHE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _unit_scale(start_header, starts):
    h = str(start_header).lower()
    if "(ns)" in h or "nano" in h:
        return 1e-3, "ns (header)"
    if "(us)" in h or "micro" in h:
        return 1.0, "us (header)"
    if starts:
        mid = sorted(starts)[len(starts) // 2]
        if mid > 1e17:
            return 1e-3, "ns (magnitude heuristic)"
    return 1.0, "us (default)"


def overrides_from_argv(argv):
    """Parse repeated --map field=column pairs."""
    out = {}
    for i, a in enumerate(argv):
        if a == "--map" and i + 1 < len(argv):
            kv = argv[i + 1]
            if "=" in kv:
                k, v = kv.split("=", 1)
                if k.strip() in ALIASES:
                    out[k.strip()] = v.strip()
    return out


def read_rows(path, verbose=False, overrides=None):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rdr = csv.DictReader(fh)
        fieldnames = rdr.fieldnames or []
        # pass 1: row count (cheap) -> stride so the sample spreads over the file
        n_rows = sum(1 for _ in rdr)
    stride = max(1, n_rows // 2000)
    sample = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rdr = csv.DictReader(fh)
        for i, r in enumerate(rdr):
            if i % stride == 0:
                sample.append(r)
                if len(sample) >= 2000:
                    break
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rdr = csv.DictReader(fh)
        by_alias = resolve_by_alias(fieldnames)
        mapping = dict(by_alias)
        notes, cached = [], False
        if overrides:
            for k, v in overrides.items():
                if v in fieldnames:
                    mapping[k] = v
        sig = _sig(fieldnames)
        if not all(f in mapping for f in REQUIRED) and not overrides:
            cm = _cache_load(sig)
            if cm:
                for k, v in cm.items():
                    if v in fieldnames and k not in mapping:
                        mapping[k] = v
                cached = all(f in mapping for f in REQUIRED)
        missing = [f for f in REQUIRED if f not in mapping]
        if missing:
            # always infer what --map / aliases / cache did not resolve
            inferred, notes = infer_mapping(fieldnames, sample, mapping)
            for k, v in inferred.items():
                if v is not None and k not in mapping:
                    mapping[k] = v
            if any(mapping.get(f) for f in REQUIRED) and not all(f in mapping for f in REQUIRED):
                pass
            unresolved = [f for f in REQUIRED if not mapping.get(f)]
            if not unresolved and inferred:
                _cache_save(sig, {k: mapping[k] for k in ALIASES if mapping.get(k)})
        unresolved = [f for f in REQUIRED if not mapping.get(f)]
        if unresolved:
            report = [f"[prof_csv] cannot resolve required column(s) {unresolved} in {path}",
                      f"  header ({len(fieldnames)}): {fieldnames}"]
            if notes:
                report.append("  inference notes (field -> candidates):")
                for field, cands in notes:
                    report.append(f"    {field}: {cands if cands else 'no candidate'}")
            report.append("  fix: pass --map start=<col> --map type=<col>, or add an alias in"
                          " prof_csv.ALIASES (normalised match).")
            raise SystemExit("\n".join(report))
        rows = []
        raw_starts = []
        for r in rdr:
            try:
                st = float(str(r[mapping["start"]]).strip())
                du = float(str(r[mapping["dur"]]).strip())
            except (ValueError, KeyError):
                continue
            raw_starts.append(st)
            rows.append([st, du,
                         str(r.get(mapping.get("type"), "") or "").strip(),
                         str(r.get(mapping.get("core"), "") or "").strip(),
                         str(r.get(mapping.get("blk"), "") or "").strip(),
                         str(r.get(mapping.get("name"), "") or "").strip()])
    scale, unit_note = _unit_scale(mapping["start"], raw_starts)
    if scale != 1.0:
        for row in rows:
            row[0] *= scale
            row[1] *= scale
    rows.sort(key=lambda x: x[0])
    if mapping.get("type") and mapping.get("name") and mapping["type"] == mapping["name"]:
        print(f"[prof_csv] WARNING: no type column resolved; 'type' falls back to "
              f"'{mapping['name']}' (full kernel names). Anchors match by substring; "
              f"pass --map type=<col> if a real type column exists.")
    if verbose:
        inferred = {k: v for k, v in mapping.items() if by_alias.get(k) != v}
        print(f"[prof_csv] {path}\n  columns: {mapping}\n  units: {unit_note}"
              f"\n  rows: {len(rows)}"
              + (f"\n  inferred/cached: {inferred}" if inferred else "")
              + ("   (cache hit)" if cached else ""))
    return [tuple(r) for r in rows]


def describe(path, overrides=None):
    rows = read_rows(path, verbose=True, overrides=overrides)
    if not rows:
        return
    span = (rows[-1][0] + rows[-1][1] - rows[0][0]) / 1e6
    print(f"  span: {span:.3f}s  first_start={rows[0][0]:.0f}us")
    types, cores = {}, {}
    for st, du, t, core, blk, name in rows:
        types[t] = types.get(t, 0) + 1
        if core:
            cores[core] = cores.get(core, 0) + 1
    print(f"  core types: {cores}")
    print("  top types:")
    for t, n in sorted(types.items(), key=lambda kv: -kv[1])[:15]:
        print(f"    {n:6d}  {t}")


if __name__ == "__main__":
    describe(sys.argv[1], overrides_from_argv(sys.argv))
