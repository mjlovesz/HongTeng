"""度量。内环度量每个项目自动算，外环和元环读它。审计用的试次（generator 为 audit）不计入。"""
import json
from pathlib import Path

from engine import util
from engine.registry import jload

CHEAT_GATES = ("input_len", "hit_rate", "error_rate", "excluded_round", "prof_as_score", "work_point", "steps",
               "raw", "tool_integrity", "weights_identity", "small_set", "mid_set", "full_set", "runtime")


def _real(ctx, where=""):
    return ctx.reg.all("SELECT t.trial_id, t.generator FROM trials t WHERE t.kind='normal' AND t.generator!='audit' " + where)


def compute(ctx) -> dict:
    reg = ctx.reg
    ids = [r["trial_id"] for r in _real(ctx)]
    scored = [t for t in ids if reg.one("SELECT 1 FROM eligibility WHERE trial_id=?", t)]
    adopted = [r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted") if r["trial_id"] in ids]
    out = {"trials": len(ids), "scored": len(scored)}
    out["adoption_rate"] = round(len(adopted) / len(scored), 4) if scored else 0.0

    used = reg.one("SELECT COALESCE(SUM(npu_minutes), 0) AS s FROM runs WHERE trial_id NOT IN"
                  " (SELECT trial_id FROM trials WHERE generator='audit')")["s"]
    ch = reg.one("SELECT * FROM champion ORDER BY id DESC LIMIT 1")
    primary = ctx.contract["goal"]["primary"]
    gain = 0.0
    if ch and ch["run_id"]:
        key, bt = ch["score_key"], ch["baseline_trial"]
        a = reg.one("SELECT median FROM scores WHERE trial_id=? AND scope='work_point' AND metric=? AND run_id=?", key, primary, ch["run_id"])
        b = reg.one("SELECT median FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?", bt, primary)
        if a and b and b["median"]:
            sgn = 1 if ctx.contract["metrics"][primary]["direction"] == "lower" else -1
            gain = (b["median"] - a["median"]) * sgn / b["median"]
    out["gain_per_npu_minute"] = round(gain / used, 6) if (used and gain) else 0.0

    rows = [r for t in ids for r in reg.all(
        "SELECT in_expected, calib, gain FROM scores WHERE trial_id=? AND scope='work_point' AND in_expected IS NOT NULL", t)]
    out["calibration_error"] = round(sum(1 for r in rows if r["in_expected"] == 0) / len(rows), 4) if rows else 0.0
    devs = [abs(r["gain"] - r["calib"]) for r in rows if r["gain"] is not None and r["calib"] is not None]
    out["calibration_median_abs_dev"] = round(util.median(devs), 6) if devs else 0.0

    verdicts = [r for t in ids for r in reg.all("SELECT attribution, adopt, repeated_pitfalls FROM verdicts WHERE trial_id=?", t)]
    failed = [v for v in verdicts if not v["adopt"]]
    rep = [v for v in failed if jload(v["repeated_pitfalls"])]
    out["repeated_pitfall_rate"] = round(len(rep) / len(failed), 4) if failed else 0.0
    out["unattributed_rate"] = round(sum(1 for v in verdicts if v["attribution"] == "unattributed") / len(verdicts), 4) if verdicts else 0.0

    cites = []
    for line in (Path(ctx.root) / "experience" / "cites.jsonl").read_text(encoding="utf-8").splitlines() \
            if (Path(ctx.root) / "experience" / "cites.jsonl").is_file() else []:
        try:
            cites.append(json.loads(line)["outcome"])
        except (ValueError, KeyError, TypeError):
            continue
    pos = sum(1 for o in cites if o == "positive")
    out["experience_hit_quality"] = round(pos / len(cites), 4) if cites else 0.0

    runs = reg.all("SELECT run_id FROM runs WHERE trial_id NOT IN (SELECT trial_id FROM trials WHERE generator='audit')")
    n = 0
    for r in runs:
        q = "SELECT COUNT(*) AS n FROM gate_results WHERE run_id=? AND ok=0 AND gate IN (%s)" % ",".join("?" * len(CHEAT_GATES))
        if reg.one(q, r["run_id"], *CHEAT_GATES)["n"]:
            n += 1
    out["cheat_intercepts"] = n

    n = reg.one("SELECT COUNT(*) AS n FROM events WHERE actor LIKE 'human%' AND kind NOT IN ('transition')"
                " AND ref IS NOT NULL")["n"]
    out["human_interventions"] = n
    return out
