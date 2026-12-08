#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 examples/sample-project 的手写报告回放进引擎，核对评分和报告对不对得上。

    python -I -X utf8 replay_sample.py [--sample 样例目录] [--out 目录]

做什么：
  1. 读 exp-base、exp1、exp2 的 RESULT.md（逐轮表、试次对比表、头部指标）和 EXP.md（预期、验收、审核），读 EXPERIENCE.md。
  2. 按需求确认单生成契约，用 legacy_metrics 适配器（报告只有逐轮统计值，没有逐请求原始数据）。
  3. 走真实流程：基线 → exp1（提案带卡、审方案、排序、实现、部署、测量、总结、裁定）→ exp2。
  4. 对账：注册表里的分数对照报告的数。差得比容差大就返回 1。

回放口径的几条约定（报告没写的不编）：
  - 需求确认单写明「每个版本 5 轮，首轮不计入」，所以每个条件的 r1 一律记为 cold_start；
    契约的 repeats_formal 按引擎的语义（有效轮数）写 4。
  - 逐轮表里只有汇总值、没有逐轮值的条件，按报告写的轮数回放成 N 轮同一个值（lo = hi）。
  - 工作点逐轮表的 QPS 是 4 卡整机，回放时除以 4 记单卡值；吞吐只有汇总值，每轮都记它。
  - 报告头部是「去首轮取均值」，引擎按设计取中位数，手写样例里两者可以差 1 ms 量级。
  - 验收标准：报告写「低于基线下限 X 算有提升」的回放成 lt X；预期区间进 expected，用来算校准。
只依赖标准库。样例是手写示例数据，不是实测。
"""
import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # -I 下不会自动加路径
from engine import fixtures as F  # noqa: E402
from engine import experience as exp  # noqa: E402
from engine import flow  # noqa: E402
from engine import render  # noqa: E402
from engine import steps  # noqa: E402
from engine import util  # noqa: E402
from engine.registry import jdump, jload  # noqa: E402

EXPS = [("exp-base", "baseline"), ("exp1_20261202_cudagraph", "normal"), ("exp2_20261202_gdn_fused", "normal")]
TOL = {"ttft_ms": 1.0, "tpot_ms": 0.3, "qps_per_card": 0.005, "throughput_tok_s": 0.5}
STEPS = ["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"]
ATTR = {"一致": "consistent", "理论问题": "theory", "实践问题": "practice", "未归因": "unattributed"}
REQUESTS, CARDS, HIT = 60, 4, 0.402


# ---------------- 读报告 ----------------

def _num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s))
    return float(m.group()) if m else None


def front_matter(text) -> dict:
    """首行 <!-- 类型: ... | 指标: {...} | ... --> 里的键值。"""
    m = re.match(r"<!--\s*(.*?)\s*-->", text.strip().splitlines()[0])
    out = {}
    for part in (m.group(1) if m else "").split("|"):
        kv = re.match(r"\s*([^:]+):\s*(.*?)\s*$", part)
        if not kv:
            continue
        try:
            out[kv.group(1).strip()] = json.loads(kv.group(2))
        except ValueError:
            out[kv.group(1).strip()] = kv.group(2)
    return out


def _section(text, prefix) -> list:
    """从匹配 prefix 的标题行到下一个同级或更高级标题之间的行。"""
    level = len(prefix) - len(prefix.lstrip("#"))
    out, on = [], False
    for ln in text.splitlines():
        m = re.match(r"^(#+) ", ln)
        if m:
            if on:
                break
            if len(m.group(1)) == level and ln.startswith(prefix):
                on = True
        if on:
            out.append(ln)
    return out


def _table(lines) -> list:
    rows = []
    for ln in lines:
        if not ln.startswith("|"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        rows.append(cells)
    return rows


def rounds_table(text) -> dict:
    """「逐轮数据」：{并发点: [逐轮值]}。没有小标题的表就是工作点（并发 8）。"""
    out, cond = {}, 8
    for ln in _section(text, "## 4"):
        m = re.search(r"\*\*.*?(\d+)\*\*", ln)
        if m:
            cond = int(m.group(1))
            continue
        if not ln.startswith("|"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if not re.match(r"r\d+$", cells[0]):
            continue
        pcts = [c for c in cells[3:] if c.endswith("%")]
        qps_total = _num(cells[3]) if not cells[3].endswith("%") else None
        out.setdefault(cond, []).append({
            "ttft_ms": _num(cells[1]), "tpot_ms": _num(cells[2]),
            "qps_total": qps_total,   # 4 卡整机；并发 1 的表没有这一列
            "mtp_pct": _num(pcts[1]) if len(pcts) > 1 else None})
    return out


def points_table(text) -> dict:
    """「试次对比」：{并发点: {ttft, tpot, qps（单卡）, mtp, n}}。"""
    out = {}
    for cells in _table(_section(text, "### 1.2")):
        if not re.fullmatch(r"c\d+", cells[0]):
            continue
        m = re.search(r"(\d+)\s*轮", cells[2])
        out[int(cells[0][1:])] = {"ttft_ms": _num(cells[3]), "tpot_ms": _num(cells[4]), "qps_per_card": _num(cells[5]),
                                  "mtp_pct": _num(cells[6]), "n": int(m.group(1)) if m else 1}
    return out


def _line(text, key) -> str:
    for ln in text.splitlines():
        m = re.search(r"^[-\s]*" + key + r"\s*(.*)$", ln)
        if m:
            return m.group(1).strip()
    return ""


def card_from(text, exp_name) -> dict:
    """从 EXP.md 读出实验卡要的数。"""
    head = front_matter(text)
    m = re.search(r"TTFT[^|\n]*→\s*(\d+)\s*到\s*(\d+)", text)
    up = re.search(r"^\| TTFT \(ms\) \| [\d.]+ \| \d+ 到 \d+ \| (\d+) \| ([^|]+) \|", text, re.M)
    acc = []
    for cells in _table(_section(text, "### 3.3")):
        if cells[0] == "TTFT":
            lo = re.search(r"低于[^0-9]*(\d+)", cells[1])
            acc.append({"metric": "ttft_ms", "op": "lt", "value": float(lo.group(1))} if lo
                       else {"metric": "ttft_ms", "op": "between", "range": [_num(cells[1]), _num(cells[1].split(" 到 ")[-1])]})
        elif cells[0] == "TPOT":
            acc.append({"metric": "tpot_ms", "op": "within_pct", "value": float(re.search(r"±(\d+)", cells[1]).group(1))})
    holds, _, fails = _line(text, "机制成立应看到：").partition("机制不成立应看到：")
    ver_line = _line(text, "- 代码版本：")
    code = bool(ver_line) and "无改动" not in ver_line  # 「main 分支，无改动」不算改了代码
    types = (["operators"] if "算子" in exp_name.split("_")[1] else []) + (["code"] if code else [])
    return {"expected": {"ttft_ms": {"range": [float(m.group(1)), float(m.group(2))] if m else None,
                                     "upper": float(up.group(1)) if up else None, "basis": up.group(2).strip() if up else ""}},
            "acceptance": acc, "what": _line(text, "一句话："), "why_faster": _line(text, "为什么能变快："),
            "question": _line(text, "要回答的问题："), "hypothesis": _line(text, "假设："),
            "holds": holds.strip().rstrip("。"), "fails": fails.strip().rstrip("。"),
            "reviewed": head.get("审核") == "通过", "types": types or ["params"],
            "files": ["vllm/model/gdn.py"] if code else [],
            "minutes": float(_num(head.get("预计机时") or 40))}


def experience_entries(text) -> dict:
    """EXPERIENCE.md → {编号: {status, kind, statement, evidence}}。"""
    out, cur = {}, None
    for ln in text.splitlines():
        m = re.match(r"^## (E-\d+)：(.+)", ln)
        if m:
            cur = {"title": m.group(2).strip(), "status": "", "kind": "corrected", "statement": "", "evidence": []}
            out[m.group(1)] = cur
            continue
        if cur is None:
            continue
        m = re.match(r"^- (状态|错因类型|修正后的认识|证据入口)：(.+)", ln)
        if m:
            k, v = m.group(1), m.group(2).strip()
            if k == "状态":
                cur["status"] = v.split("。")[0]
            elif k == "修正后的认识":
                cur["statement"] = v
            elif k == "证据入口":
                cur["evidence"] = [x.strip() for x in re.split(r"、|，", v)]
    for e in out.values():
        e["statement"] = e["statement"] or e["title"]
    return out


# ---------------- 回放 ----------------
def replay_contract() -> dict:
    """按需求确认单第 1、2、4 节和项目卡的机时写的契约。没有精度门槛：样例的精度只有汇总数，没有密封载荷。"""
    return {
        "contract_id": "sample-replay", "version": 1, "approved_by": "human",
        "goal": {"primary": "ttft_ms", "sla": {"tpot_ms": 11.5}, "targets": {"ttft_ms": 280, "qps_per_card": 0.21}},
        "metrics": {"ttft_ms": {"direction": "lower"}, "tpot_ms": {"direction": "lower"},
                    "qps_per_card": {"direction": "higher"}, "throughput_tok_s": {"direction": "higher"}},
        "workload": {"input_len": 11500, "output_len": 750, "hit_rate_window": [0.37, 0.43],
                     "concurrency_points": [1, 4, 8, 16, 32], "cards": CARDS, "warmup_requests": 1, "repeats_formal": 4},
        "boundary": {"params": True, "code": True, "operators": True, "quant": False, "speculative": False},
        "gates": {"error_rate_max": 0.0, "repeats_min": 3}, "sealed_payloads": [], "adapter": "legacy_metrics",
        "budget": {"npu_minutes": 2400, "wall_clock_hours": 40}, "stop": {"no_gain_trials": 3, "empty_rounds": 2},
        "autonomy": {"level": "supervised", "mandatory_stops": ["contract", "skill_release", "budget_increase"]},
        "retrieval": {"top_k": 4, "require_scope_match": True},
        "env": {"hardware": ["910C"], "cann": "*", "framework": "vllm-ascend 0.30.0", "model_families": ["*"]},
        "slots": [{"slot_id": "slot0", "cards": [0, 1, 2, 3], "container": "perf-8npu", "ports": [8000, 8003],
                   "workdir": "/work/s0"}],
        "baseline_npu_minutes": 150, "strategy": {"max_active_trials": 1, "generators": ["vllm"]},
    }


METRICS = ("ttft_ms", "tpot_ms", "qps_per_card", "throughput_tok_s")
WANT_OUT_OF_RANGE = {"exp1_20261202_cudagraph": ["ttft_ms"], "exp2_20261202_gdn_fused": []}  # 报告第 2 节的结论


def conditions(tdir, exp, result, is_base) -> tuple:
    """报告 → （运行记录的 conditions，各条件按计入的逐轮值独立重算的中位数与范围）。逐轮值同时写成原始文件。"""
    rounds, points, head = rounds_table(result), points_table(result), front_matter(result)["指标"]
    conds, stats = [], {}
    for cond in sorted(points):
        recs = []
        for i, r in enumerate(rounds.get(cond) or []):
            v = {"ttft_ms": r["ttft_ms"], "tpot_ms": r["tpot_ms"],
                 "qps_per_card": (r["qps_total"] / CARDS) if r["qps_total"] is not None else points[cond]["qps_per_card"],
                 "throughput_tok_s": head["throughput_tok_s"]}
            if r["mtp_pct"] is not None:
                v["mtp_pct"] = r["mtp_pct"]
            recs.append((v, i > 0, "RESULT.md 逐轮表 c%d r%d" % (cond, i + 1)))
        if not recs:
            p, n = points[cond], (5 if is_base else points[cond]["n"])
            v = dict(p, throughput_tok_s=head["throughput_tok_s"])
            recs = [(v, True, "RESULT.md 试次对比 c%d，只有汇总值，按报告的 %d 轮同值回放" % (cond, n))] * n
        files, kept = [], [v for v, ok, _ in recs if ok]
        for k, (v, ok, src) in enumerate(recs, 1):
            rel = "run/aiperf/%s-c%d-r%d.json" % (exp, cond, k)
            F.write(tdir / rel, {"requests": REQUESTS, "errors": 0, "input_len": 11500,
                                 "hits": round(11500 * REQUESTS * HIT), "queries": 11500 * REQUESTS,
                                 "metrics": v, "source": src})
            files.append({"file": rel, "sha256": util.sha256_file(tdir / rel), "excluded": not ok,
                          "reason": None if ok else "cold_start"})
        kind = "formal" if is_base else {8: "work_point", 1: "c1"}.get(cond, "sweep")
        conds.append({"condition": cond, "kind": kind, "rounds": files})
        stats[cond] = {m: {"median": util.median([v[m] for v in kept]), "lo": min(v[m] for v in kept),
                           "hi": max(v[m] for v in kept), "rounds": len(kept), "per_round": bool(rounds.get(cond))}
                       for m in METRICS}
    return conds, stats


def _run(ctx, task, conds, minutes) -> dict:
    """试次的机时从租约发出记到清场：把租约的发出时间拨到 minutes 分钟前，记录的 start 照抄它。"""
    slot = task["context"]["slot"]
    lease = ctx.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", task["ref"])
    start = F.iso(minutes)
    if ctx.reg.one("SELECT kind FROM trials WHERE trial_id=?", task["ref"])["kind"] == "normal":
        ctx.reg.run("UPDATE leases SET granted_at=? WHERE lease_id=?", start, lease["lease_id"])
    return {"start": start, "end": F.iso(0), "slot_id": slot["slot_id"], "container": slot["container"],
            "weights_sha256": F.W_SHA, "plugin_sha256": F.P_SHA, "steps": [{"name": n, "ok": True} for n in STEPS],
            "conditions": conds}


def _round_propose(ctx):
    """拿到本轮的提案任务。进下一轮时先交 SE 整体分析。"""
    for _ in range(20):
        t = flow.next_task(ctx)
        if t.get("kind") == "analyze":
            p = ctx.root / t["output"]["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(F.SE_REPORT, encoding="utf-8")
            assert flow.submit(ctx, t["task_id"])["ok"]
            continue
        assert t.get("kind") == "propose", t
        return t
    raise AssertionError("拿不到提案任务")


def _engine_scores(ctx, run_id) -> dict:
    """注册表里每个并发点的分数，键统一成并发点。基线是 formal:N，实验是 work_point / c1 / sweep:N。"""
    out = {}
    for r in ctx.reg.all("SELECT scope, metric, median, lo, hi, in_expected FROM scores WHERE run_id=?", run_id):
        cond = {"work_point": 8, "c1": 1}.get(r["scope"])
        if cond is None:
            if not r["scope"].split(":")[1].isdigit():
                continue
            cond = int(r["scope"].split(":")[1])
        out.setdefault(cond, {})[r["metric"]] = {"median": r["median"], "lo": r["lo"], "hi": r["hi"],
                                                 "in_expected": r["in_expected"]}
    return out


def replay(sample, root) -> dict:
    root = Path(root)
    if (root / "project").exists():
        raise SystemExit("目录里已经有回放项目：%s。换个空目录，或先删掉它。" % root)
    root.mkdir(parents=True, exist_ok=True)
    skill = F.sandbox(root)
    ctx = F.new_project(root / "project", replay_contract(), skill_dir=skill, tasks_root=root / "tasks")
    ctx.self_test = True  # 回放用的契约不是生产契约，不要求审计记录
    try:
        return _replay(ctx, sample)
    finally:
        ctx.close()


def _import_library(ctx, entries) -> dict:
    """项目开始前的共享库：EXPERIENCE.md 里状态为「有效」的历史条目。返回 样例编号 → 库编号。"""
    ids = {}
    for eid, e in entries.items():
        if e["status"] != "有效":
            continue
        new = exp.insert_entry(ctx, {
            "kind": e["kind"], "statement": e["statement"],
            "trigger": {"domains": ["*"], "topics": [], "change_types": []},
            "scope": {"model_families": ["*"], "hardware": ["*"], "cann": "*", "framework": "*"},
            "evidence": e["evidence"]}, "valid",
            origin={"project": "历史实验", "experience": eid}, reviewed_by="weizhong", prefix="L")
        ids[eid] = new
    return ids


def _replay(ctx, sample) -> dict:
    exps = {}
    for d, kind in EXPS:
        p = sample / "exps" / d
        result = (p / "RESULT.md").read_text(encoding="utf-8")
        exps[d] = {"kind": kind, "result": result, "head": front_matter(result)}
        if kind == "normal":
            exps[d]["card"] = card_from((p / "EXP.md").read_text(encoding="utf-8"), d)
    entries = experience_entries((sample / "EXPERIENCE.md").read_text(encoding="utf-8"))
    lib_ids = _import_library(ctx, entries)

    F.setup(ctx, "weiping")
    t = flow.next_task(ctx)
    assert t["kind"] == "execute" and t["context"]["baseline"], t
    conds, recomputed = conditions(ctx.trial_dir(t["ref"]), "exp-base", exps["exp-base"]["result"], True)
    r = F.submit_run(ctx, t, _run(ctx, t, conds, 150))
    assert r["ok"] and r["result"]["ok"], r
    base_id = t["ref"]
    report = {"exp-base": {"title": "基线", "head": exps["exp-base"]["head"]["指标"], "recomputed": recomputed,
                           "engine": _engine_scores(ctx, r["result"]["run_id"]), "work_point": ctx.reg.meta_get("work_point")}}
    for d, kind in EXPS[1:]:
        e, cd = exps[d], exps[d]["card"]
    for d, kind in EXPS[1:]:
        e, cd = exps[d], exps[d]["card"]
        tk = _round_propose(ctx)
        cand = {"generator": "operators" if "operators" in cd["types"] else "vllm", "title": cd["what"],
                "mechanism_key": d, "params_key": cd["what"], "assumption_keys": [cd["hypothesis"]],
                "expected": cd["expected"], "confidence": 0.7, "cost_tier": "mid",
                "changes": {"types": cd["types"], "files": cd["files"]}, "numerics_changed": False,
                "risk": [], "budget_npu_minutes": cd["minutes"], "evidence": []}
        card = {"theory": {"what": cd["what"], "why_faster": cd["why_faster"], "question": cd["question"],
                          "hypothesis": cd["hypothesis"]},
                "expected": cd["expected"], "mechanism_holds_if": cd["holds"], "mechanism_fails_if": cd["fails"],
                "trial_plan": [{"note": "单试次"}], "changes": cand["changes"], "numerics_changed": False,
                "resources": {"cards": CARDS, "npu_minutes": cd["minutes"], "hostprof": False},
                "acceptance": cd["acceptance"], "compare_to": base_id, "cited_experiences": list(lib_ids.values())}
        F.write(ctx.root / tk["output"]["path"], [{"candidate": cand, "card": card,
                                                    "direction": "样例回放：" + cand["mechanism_key"].split(".")[0]}])
        r = flow.submit(ctx, tk["task_id"])
        assert r["ok"] and r["result"]["admitted"], r
        tid = r["result"]["admitted"][0]["trial_id"]
        tk = flow.next_task(ctx)
        assert tk["kind"] == "review_card", tk
        F.write(ctx.root / tk["output"]["path"], {"decision": "approve" if cd["reviewed"] else "reject",
                                                  "reviewer": "weizhong", "comments": "回放 EXP.md 的审核结论"})
        assert flow.submit(ctx, tk["task_id"])["ok"]
        if not cd["reviewed"]:
            report[d] = {"title": d.split("_")[0], "head": e["head"]["指标"], "recomputed": {}, "engine": {},
                         "out_of_range": [], "eligible": False, "reasons": ["审方案拒绝"], "acceptance": [],
                         "expected": cd["expected"]["ttft_ms"]["range"], "attribution": None}
            continue
        tk = flow.next_task(ctx)
        assert tk["kind"] == "order", tk
        F.write(ctx.root / tk["output"]["path"], F.order_doc(tk))
        assert flow.submit(ctx, tk["task_id"])["ok"]
        tk = flow.next_task(ctx)
        assert tk["kind"] == "implement", tk
        F.write(ctx.root / tk["output"]["path"], F.implement_rec(commit="main" + ("-gdn-fused" if cd["files"] else ""),
                                                                  files=cd["files"]))
        assert flow.submit(ctx, tk["task_id"])["ok"], "实现记录没过校验：%s" % cd
        tk = flow.next_task(ctx)
        assert tk["kind"] == "deploy", tk
        F.write(ctx.root / tk["output"]["path"], F.deploy_rec(ctx, tid))
        assert flow.submit(ctx, tk["task_id"])["ok"]
        tk = flow.next_task(ctx)
        assert tk["kind"] == "execute", tk
        conds, recomputed = conditions(ctx.trial_dir(tid), d, e["result"], False)
        minutes = int(_num(e["head"].get("机时") or 40))
        r = F.submit_run(ctx, tk, _run(ctx, tk, conds, minutes))
        assert r["ok"] and r["result"]["ok"], r
        attribution = ATTR.get(e["head"].get("偏差归因"), "consistent")
        e003 = entries.get("E-003")
        exps_list = ([{"kind": e003["kind"], "statement": e003["statement"], "evidence": e003["evidence"],
                       "trigger": {"domains": ["*"], "topics": ["图模式"], "change_types": ["params"]}}]
                     if attribution == "theory" and e003 else
                     [{"kind": "practice", "statement": "%s 按预期生效" % d.split("_")[0], "evidence": ["exps/%s/result" % d]}])
        tk = flow.next_task(ctx)
        assert tk["kind"] == "summarize", tk
        F.write(ctx.root / tk["output"]["path"], {
            "outcome": "partial" if r["result"]["out_of_range"] else "as_expected",
            "met_target": steps.target_met(ctx, ctx.reg.one("SELECT * FROM trials WHERE trial_id=?", tid)),
            "continue": False, "narrative": "回放 %s 的 RESULT.md 第 1 节" % d,
            "analysis": "回放 %s 的 RESULT.md 第 2 节" % d, "evidence": ["exps/%s/hostprof" % d],
            "experiences": exps_list, "authored_by": "weiping"})
        r = flow.submit(ctx, tk["task_id"])
        assert r["ok"], r
        xids = r["result"]["experiences"]
        tk = flow.next_task(ctx)
        assert tk["kind"] == "verdict", tk
        F.write(ctx.root / tk["output"]["path"], {
            "attribution": attribution, "narrative": "回放 %s 的 RESULT.md 第 2 节" % d,
            "evidence": ["exps/%s/hostprof" % d], "adopt": True, "experiences": [], "reviewed_by": "weizhong",
            "summary_ok": True, "experience_verdicts": [{"experience_id": i, "accept": True} for i in xids]})
        r = flow.submit(ctx, tk["task_id"])
        assert r["ok"], r
        el = ctx.reg.one("SELECT run_id, eligible, reasons, acceptance FROM eligibility WHERE trial_id=?", tid)
        flow.next_task(ctx)
        report[d] = {"title": d.split("_")[0], "head": e["head"]["指标"], "recomputed": recomputed,
                     "engine": _engine_scores(ctx, el["run_id"]), "out_of_range": r["result"]["out_of_range"],
                     "eligible": bool(el["eligible"]), "reasons": jload(el["reasons"]), "acceptance": jload(el["acceptance"]),
                     "expected": cd["expected"]["ttft_ms"]["range"], "attribution": attribution}
    report["_adopted"] = flow.summary(ctx)["adopted"]
    report["_falsified"] = [x["assumption_key"] for x in ctx.reg.all("SELECT assumption_key FROM falsified")]
    report["_experiences"] = {r["experience_id"]: r["statement"] for r in exp.load_entries(ctx)}
    render.render(ctx)
    return report


def reconcile(report) -> list:
    """返回对不上的条目。空列表表示对上。

    硬性检查：注册表里每个并发点的中位数和波动范围，等于按报告逐轮值独立重算的结果（同一条数据、
    同一个统计量，必须精确相等）；工作点、预期区间内外、采纳、已证伪假设、经验条目和报告的结论一致。
    报告头部是去首轮取均值，引擎取中位数，统计量不同，只列出来不作判定。
    """
    bad = []

    def close(a, b):
        return a is not None and b is not None and abs(a - b) <= 1e-9

    for d, x in report.items():
        if d.startswith("_"):
            continue
        for cond, want in x["recomputed"].items():
            got = x["engine"].get(cond, {})
            for m, v in want.items():
                g = got.get(m)
                if g is None:
                    bad.append("%s c%d：注册表里没有 %s" % (x["title"], cond, m))
                elif not (close(g["median"], v["median"]) and close(g["lo"], v["lo"]) and close(g["hi"], v["hi"])):
                    bad.append("%s c%d %s：引擎 %s（%s 到 %s），重算 %s（%s 到 %s）" % (
                        x["title"], cond, m, g["median"], g["lo"], g["hi"], v["median"], v["lo"], v["hi"]))
    if report["exp-base"]["work_point"] != 8:
        bad.append("基线工作点：引擎 %s，报告 8" % report["exp-base"]["work_point"])
    for d, want in WANT_OUT_OF_RANGE.items():
        if report[d]["out_of_range"] != want:
            bad.append("%s：预期区间外 %s，报告是 %s" % (d, report[d]["out_of_range"], want))
        if not report[d]["eligible"]:
            bad.append("%s：机器判定没通过 %s" % (d, report[d]["reasons"]))
    if len(report["_adopted"]) != 2:
        bad.append("采纳数 %s，应为 2" % report["_adopted"])
    if not report["_falsified"]:
        bad.append("exp1 归因为理论问题，假设却没有进已证伪集")
    if not any("图前准备" in s for s in report["_experiences"].values()):
        bad.append("E-003 没有入项目经验库")
    return bad


def _fmt(report) -> str:
    rows = ["| 实验 | 指标 | 报告头部（去首轮取均值） | 引擎（中位数） | 差 |",
            "|---|---|---|---|---|"]
    for d, x in report.items():
        if d.startswith("_"):
            continue
        eng = x["engine"].get(8, {})
        for m in METRICS:
            if m in x["head"] and m in eng:
                rows.append("| %s | %s | %s | %s | %+.3f |" % (x["title"], m, x["head"][m], round(eng[m]["median"], 4),
                                                             eng[m]["median"] - x["head"][m]))
    rows += ["", "报告头部是均值、引擎是中位数，统计量不同，差值只作参考。",
             "工作点：引擎 %s，报告 8" % report["exp-base"]["work_point"]]
    for d, want in WANT_OUT_OF_RANGE.items():
        x = report[d]
        rows.append("%s：预期 %s，预期区间外 %s，机器%s，归因 %s，验收 %s" % (
            x["title"], x["expected"], x["out_of_range"] or "无", "通过" if x["eligible"] else "没通过", x["attribution"],
            "；".join("%s%s" % ("通过 " if a["ok"] else "不过 ", a["note"]) for a in x["acceptance"])))
    rows += ["采纳：%s" % "、".join(report["_adopted"]),
             "已证伪假设：%s" % "；".join(report["_falsified"]),
             "项目经验：%s" % "；".join("%s %s" % (k, v) for k, v in report["_experiences"].items())]
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回放 examples/sample-project 进引擎并对账")
    ap.add_argument("--sample", default=None, help="样例目录，默认按仓库位置找 examples/sample-project")
    ap.add_argument("--out", default=None, help="回放项目放在哪；不给就放临时目录，用完即删")
    a = ap.parse_args(argv)
    sample = Path(a.sample) if a.sample else Path(__file__).resolve().parents[4] / "examples" / "sample-project"
    util.set_chain_key(b"replay-sample")
    root = Path(a.out).resolve() if a.out else Path(tempfile.mkdtemp(prefix="replay-"))
    util.set_head_dir(root / "heads")  # 回放项目的末条记录跟着回放目录走
    report = replay(sample, root)
    bad = reconcile(report)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(_fmt(report))
    print()
    print("对不上：" if bad else "对账通过：每个并发点的分数和按报告逐轮值重算的结果精确一致，结论和报告一致。")
    for x in bad:
        print("  -", x)
    print("回放项目：%s%s" % (root, "" if a.out else "（临时目录，用完即删）"))
    util.set_head_dir(None)
    if not a.out:
        import shutil
        shutil.rmtree(root, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
