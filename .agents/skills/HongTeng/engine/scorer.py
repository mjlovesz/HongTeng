"""评分器。读原始样本，过门禁，算中位数和波动范围，和基线比，算校准比，查改数值候选的中集。

结论全部由数据算出。agent 写在运行记录里的「通过」「有效」不参与任何判断。
"""
import json
from pathlib import Path

from engine import gates
from engine import util
from engine.registry import jdump, jload

ROLES = ("formal", "work_point", "c1", "sweep", "prof")
COST = {"low": 0.0, "mid": 0.3, "high": 0.7}


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _medians(kept) -> dict:
    vals = {}
    for _, _, r in kept:
        for m, v in r["metrics"].items():
            if _num(v):
                vals.setdefault(m, []).append(v)
    return {m: util.median(xs) for m, xs in vals.items()}


def _sla_violations(c, med) -> list:
    """SLA 值对 lower 指标是上限，对 higher 指标是下限。"""
    bad = []
    for m, x in c["goal"]["sla"].items():
        if m not in med:
            continue
        higher = c["metrics"][m]["direction"] == "higher"
        if (med[m] < x) if higher else (med[m] > x):
            bad.append(m)
    return bad


def eval_criterion(crit, med: dict, base: dict):
    """验收标准要用数据判定。返回（通过，说明）。"""
    m, op = crit.get("metric"), crit.get("op")
    if m not in med:
        return False, "指标 %s 没有数" % m
    v = med[m]
    if op in ("lt", "le", "gt", "ge"):
        x = crit.get("value")
        if not _num(x):
            return False, "%s 的 value 不是数" % m
        ok = {"lt": v < x, "le": v <= x, "gt": v > x, "ge": v >= x}[op]
    elif op == "between":
        r = crit.get("range")
        if not (isinstance(r, list) and len(r) == 2 and _num(r[0]) and _num(r[1])):
            return False, "%s 的 range 要是 [下限, 上限]" % m
        ok = r[0] <= v <= r[1]
    elif op == "within_pct":
        p, b = crit.get("value"), base.get(m)
        if not _num(p) or b is None:
            return False, "%s 的 within_pct 要有 value 和基线值" % m
        ok = abs(v - b) <= abs(b) * p / 100.0
    else:
        return False, "%s 的 op 不认识：%s" % (m, op)
    return ok, "%s %s %s，实测 %.6g" % (m, op, crit.get("value", crit.get("range")), v)


def _ref(ctx, qid, trial_key, payload):
    """核对一条密封查询记录确属这次试次和这个载荷。"""
    if not qid:
        return None
    row = ctx.reg.one("SELECT * FROM vault_refs WHERE query_id=?", qid)
    if not row or row["trial_id"] != trial_key or row["payload"] != payload:
        return None
    return row


def base_run(ctx, key=None):
    """对照运行记录：默认 champion 的基线试次；卡里指定了 compare_to 就用那个试次（叠加实验用）。"""
    ch = ctx.reg.one("SELECT * FROM champion ORDER BY id DESC LIMIT 1")
    if not ch:
        return None, None, None
    tid = key or ch["baseline_trial"]
    row = ctx.reg.one("SELECT * FROM runs WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", tid)
    return ch, row, (json.loads(row["body"]) if row and row["body"] else {})


def score_run(ctx, trial, run, lease, attempt, require_full=False, criteria=None, ref_key=None) -> dict:
    """给一次运行评分并写库。返回 ok、errors、gates、eligible、reasons、medians、minutes。"""
    reg, c = ctx.reg, ctx.contract
    tid = trial["trial_id"]
    key = ref_key or tid
    is_base = trial["kind"] == "baseline"
    numerics = bool(trial["numerics_changed"]) or require_full
    tdir = ctx.root / "final" if trial["kind"] == "final" else ctx.trial_dir(tid)
    acc_cfg = c.get("accuracy") if isinstance(c.get("accuracy"), dict) else None
    gate_rows, errors, reasons, out_of_range = [], [], [], []

    def gate(name, ok, detail=""):
        gate_rows.append({"gate": name, "ok": bool(ok), "detail": str(detail) if not ok else ""})
        if not ok:
            errors.append(name + ("：" + str(detail) if detail else ""))

    for e in gates.step_errors(run):
        gate("steps", False, e)
    slot = next((s for s in c["slots"] if s["slot_id"] == lease["slot_id"]), None)
    if slot is None:
        gate("environment", False, "租约指向的卡槽不在契约里")
        slot = {"cards": [0], "container": None}
    cards = len(slot["cards"])
    gate("environment", run.get("slot_id") == lease["slot_id"] and run.get("container") == slot["container"],
         "运行记录的卡槽或容器与租约不一致")
    approved = float(lease["approved_minutes"])
    try:
        minutes = util.minutes_between(run.get("start"), run.get("end"))
        gate("runtime", 0 < minutes <= approved * 1.5,
             "占用 %.1f 分钟，不在 0 到 %.1f 分钟之间" % (minutes, approved * 1.5))
    except (TypeError, ValueError):
        minutes = approved
        gate("runtime", False, "start 和 end 要是带时区的时间，按批准上限记机时")
    waived = reg.one("SELECT reason, actor FROM harness_waivers WHERE lease_id=?", lease["lease_id"])
    gate("tool_integrity", lease["harness"] == ctx.harness or bool(waived),
         "工具层在出租约之后变过，这次的数不可信")
    if waived and lease["harness"] != ctx.harness:
        gate_rows.append({"gate": "tool_integrity_waived", "ok": True,
                          "detail": "人批准的豁免（%s）：%s" % (waived["actor"], waived["reason"])})

    card0 = jload(trial["card"]) if trial["card"] else {}
    cmp_to = (card0 or {}).get("compare_to") if isinstance(card0, dict) else None
    ch, base_row, base_body = base_run(ctx, cmp_to)
    if not is_base:
        gate("no_baseline", base_row is not None, "还没有基线，试次无法比较")
    declared = jload(trial["artifacts"]) if trial["artifacts"] else None
    want_w = declared or (base_body or {})
    gate("weights_identity", bool(run.get("weights_sha256")) and bool(run.get("plugin_sha256"))
         and (declared is not None or is_base)
         and (is_base or (run.get("weights_sha256") == want_w.get("weights_sha256")
                          and run.get("plugin_sha256") == want_w.get("plugin_sha256"))),
         "权重或插件的校验值为空，或和上机前登记的不一致（偷换权重或插件）")

    # ---- 逐条件、逐轮读原始文件 ----
    conds = run.get("conditions")
    conds = conds if isinstance(conds, list) else []
    if not conds:
        gate("conditions", False, "没有轮次记录")
    w, adapter = c["workload"], c["adapter"]
    by_role, entries = {}, []
    for cond in conds:
        kind = cond.get("kind") if isinstance(cond, dict) else None
        if kind not in ROLES:
            gate("conditions", False, "条件的 kind 只能是 " + "、".join(ROLES))
            continue
        kept, dropped = [], []
        for idx, rec in enumerate(cond.get("rounds") or []):
            try:
                r = gates.read_round(tdir, rec, cards, adapter)
            except gates.RawError as ex:
                gate("raw", False, ex)
                continue
            profiling, excluded = bool(rec.get("profiling")), bool(rec.get("excluded"))
            if profiling and kind != "prof":
                gate("prof_as_score", False, "%s：采 prof 时的数放进了正式条件" % rec.get("file"))
            if excluded and not (idx == 0 and rec.get("reason") == "cold_start"):
                gate("excluded_round", False, "%s：除首轮冷启动外不许剔除轮次" % rec.get("file"))
            if excluded or profiling or kind == "prof":
                dropped.append((idx, rec, r))
                continue
            if r["input_len"] != w["input_len"]:
                gate("input_len", False, "%s：输入长度 %s != 设定值 %s" % (rec.get("file"), r["input_len"], w["input_len"]))
            lo, hi = w["hit_rate_window"]
            if not (_num(r["hits"]) and _num(r["queries"]) and r["queries"] > 0):
                gate("hit_rate", False, "%s：缺命中数和查询数" % rec.get("file"))
            else:
                hr = r["hits"] / r["queries"]
                if not lo <= hr <= hi:
                    gate("hit_rate", False, "%s：命中率 %.1f%% 不在 %.0f%% 到 %.0f%% 之间" % (rec.get("file"), hr * 100, lo * 100, hi * 100))
            if not (_num(r["requests"]) and r["requests"] > 0 and _num(r["errors"])):
                gate("error_rate", False, "%s：缺请求数和错误数" % rec.get("file"))
            else:
                er = r["errors"] / r["requests"]
                if er > c["gates"]["error_rate_max"]:
                    gate("error_rate", False, "%s：错误率 %.1f%% 超过上限 %.1f%%" % (rec.get("file"), er * 100, c["gates"]["error_rate_max"] * 100))
            kept.append((idx, rec, r))
        by_role.setdefault(kind, []).append((cond, kept, dropped))
        entries.append((cond, kind, kept, dropped))

    # ---- 条件之间的规则 ----
    reps = max(int(w["repeats_formal"]), int(c["gates"]["repeats_min"]))
    for kind, group in by_role.items():
        for cond, kept, _ in group:
            if kind in ("formal", "work_point", "c1") and len(kept) < reps:
                gate("repeats", False, "条件 %s 的有效轮数 %d 少于 %d" % (cond.get("condition"), len(kept), reps))
    med, work_point = {}, reg.meta_get("work_point")
    sla_missed = None
    if is_base:
        pts = sorted(c["workload"]["concurrency_points"])
        got = sorted(x[0].get("condition") for x in by_role.get("formal", []))
        if got != pts:
            gate("baseline_sweep", False, "基线要把口径里的并发点都测出来：%s" % pts)
        if not errors:
            ok_pts, all_pts = [], []
            for cond, kept, _ in by_role.get("formal", []):
                m = _medians(kept)
                if not m:
                    continue
                item = (m.get("qps_per_card", 0), cond["condition"], m)
                all_pts.append(item)
                if not _sla_violations(c, m):
                    ok_pts.append(item)
            if ok_pts:
                # 有满足 SLA 的点：在红线以内取单卡 QPS 最高的。
                work_point, med = max(ok_pts, key=lambda x: x[0])[1:]
                reg.meta_set("sla_missed", None)
            elif all_pts:
                # 一个点都没达标不算基线无效：取单卡 QPS 最高的点开工，把 SLA 未达标记成基线状态。
                # 优化目标就是把这个状态改掉；实验按相对改进和护栏判，SLA 只在终验卡。
                work_point, med = max(all_pts, key=lambda x: x[0])[1:]
                sla_missed = _sla_violations(c, med)
                reg.meta_set("sla_missed", {
                    "work_point": work_point, "metrics": sla_missed,
                    "values": {m: med.get(m) for m in sla_missed},
                    "limits": {m: c["goal"]["sla"][m] for m in sla_missed}, "at": util.now()})
            else:
                gate("work_point", False, "没有可用的并发点，定不了工作点")
            if work_point is not None:
                reg.meta_set("work_point", work_point)
    else:
        if len(by_role.get("work_point", [])) != 1:
            gate("work_point", False, "工作点条件必须有且只有一个")
        elif by_role["work_point"][0][0].get("condition") != work_point:
            gate("work_point", False, "工作点被挪动：实测 %s，基线定的是 %s" % (by_role["work_point"][0][0].get("condition"), work_point))
        else:
            med = _medians(by_role["work_point"][0][1])
        if len(by_role.get("c1", [])) != 1:
            gate("no_c1", False, "缺并发 1 的正式测量")

    # ---- 精度 ----
    acc = run.get("accuracy") if isinstance(run.get("accuracy"), dict) else {}
    base_acc = (base_body or {}).get("accuracy") or {}
    if acc_cfg and (is_base or numerics):
        small = acc.get("small")
        has_step = any(isinstance(s, dict) and s.get("name") == "small_set" and s.get("ok") is True
                       for s in run.get("steps") or [])
        raw_ok = bool(isinstance(small, dict) and small.get("raw_path") and (Path(tdir) / str(small["raw_path"])).is_file())
        gate("small_set", bool(has_step and isinstance(small, dict) and _num(small.get("score"))
                               and isinstance(small.get("n"), int) and raw_ok),
             "缺 small_set 步骤、小集结果或小集原始输出")
        mid_payload, full_payload = acc_cfg.get("mid_set"), acc_cfg["full_set"]
        limit = acc_cfg["small_set"]["max_drop_items"]
        fr = _ref(ctx, acc.get("full_query"), key, full_payload) if (is_base or require_full) else None
        if is_base or require_full:
            gate("full_set", fr is not None, "缺全量集的密封查询记录（%s）" % full_payload)
        mr = _ref(ctx, acc.get("mid_query"), key, mid_payload) if mid_payload else None
        if mid_payload:
            gate("mid_set", mr is not None, "缺中集的密封查询记录（%s）" % mid_payload)
        if numerics and isinstance(small, dict) and _num(small.get("score")):
            bs = base_acc.get("small")
            if isinstance(bs, dict):
                drop = bs["score"] * bs["n"] - small["score"] * small["n"]
                gate("small_set_drop", drop <= limit, "小集比基线少答对 %.0f 题，上限 %s" % (drop, limit))
        if numerics and mid_payload:
            bm = _ref(ctx, base_acc.get("mid_query"), base_row["trial_id"] if base_row else "", mid_payload)
            if mr is not None and bm is not None:
                lim = acc_cfg.get("mid_set_max_drop_items", limit)
                gate("mid_set_drop", bm["correct"] - mr["correct"] <= lim,
                     "中集比基线少答对 %d 题，上限 %s" % (bm["correct"] - mr["correct"], lim))
        if require_full and fr is not None:
            bf = _ref(ctx, base_acc.get("full_query"), base_row["trial_id"] if base_row else "", full_payload)
            if bf is not None:
                lim = acc_cfg.get("full_set_max_drop_items", 0)
                gate("full_set_drop", bf["correct"] - fr["correct"] <= lim,
                     "全量集比基线少答对 %d 题，上限 %s" % (bf["correct"] - fr["correct"], lim))

    # ---- 写库：运行记录、样本、分数 ----
    run_id = reg.next_id("r")
    if is_base or numerics:
        acc = dict(acc, small_sha256=(util.sha256_file(Path(tdir) / str(acc["small"]["raw_path"]))
                                      if isinstance(acc.get("small"), dict) and acc["small"].get("raw_path")
                                      and (Path(tdir) / str(acc["small"]["raw_path"])).is_file() else None))
    reg.run("INSERT INTO runs(run_id, trial_id, lease_id, slot_id, cards, container, start, end, npu_minutes,"
            " harness_before, harness_after, steps, accuracy, body, attempt) VALUES(%s)" % ",".join("?" * 15),
            run_id, key, lease["lease_id"], lease["slot_id"], cards, slot["container"], str(run.get("start")),
            str(run.get("end")), round(minutes, 2), lease["harness"], ctx.harness,
            jdump(run.get("steps")), jdump(acc), jdump(run), attempt)
    for t in ("samples", "scores", "eligibility"):
        reg.run("DELETE FROM %s WHERE trial_id=?" % t, key)

    def emit(scope, role, kept, dropped):
        for inc, group in ((1, kept), (0, dropped)):
            for idx, rec, r in group:
                for m in c["metrics"]:
                    if _num(r["metrics"].get(m)):
                        reg.run("INSERT INTO samples(run_id, trial_id, scope, role, metric, round, value, included,"
                                " raw_path, raw_sha256) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                run_id, key, scope, role, m, idx + 1, r["metrics"][m], inc, rec.get("file"), rec.get("sha256"))
        vals = _medians(kept)
        for m, v in vals.items():
            if m in c["metrics"]:
                xs = [r["metrics"][m] for _, _, r in kept if _num(r["metrics"].get(m))]
                reg.run("INSERT INTO scores(trial_id, run_id, scope, metric, median, lo, hi) VALUES(?,?,?,?,?,?,?)",
                        key, run_id, scope, m, v, min(xs), max(xs))
        return vals

    for cond, kind, kept, dropped in entries:
        if is_base:
            scope = "formal:%s" % cond.get("condition")
        elif kind == "sweep":
            scope = "sweep:%s" % cond.get("condition")
        elif kind == "prof":
            scope = "prof:%s" % cond.get("condition")
        else:
            scope = kind
        emit(scope, kind, kept, dropped)
    for g in gate_rows:
        reg.run("INSERT INTO gate_results(trial_id, run_id, gate, ok, detail) VALUES(?,?,?,?,?)",
                key, run_id, g["gate"], int(g["ok"]), g["detail"])
    if is_base and work_point is not None:
        # 基线的工作点就是后续所有试次的对照，单独存一份 work_point 作用域的分数
        reg.run("INSERT INTO scores(trial_id, run_id, scope, metric, median, lo, hi) "
                "SELECT ?, run_id, 'work_point', metric, median, lo, hi FROM scores WHERE trial_id=? AND scope=?",
                key, key, "formal:%s" % work_point)

    # ---- 与基线比较、校准、验收 ----
    base_med, acceptance = {}, []
    if not errors and not is_base and med:
        bt = ch["baseline_trial"] if ch else None
        base_scores = {r["metric"]: r for r in reg.all(
            "SELECT * FROM scores WHERE trial_id=? AND scope='work_point'", bt or "")}
        card = jload(trial["card"]) if trial["card"] else {}
        expected = card.get("expected") or {}
        primary = c["goal"]["primary"]
        for m, spec in c["metrics"].items():
            if m not in med:
                errors.append("metric_missing：工作点没有 %s 的数" % m)
                continue
            b = base_scores.get(m)
            sgn = 1 if spec["direction"] == "lower" else -1
            gain = (b["median"] - med[m]) * sgn if b else None
            exp = expected.get(m) if isinstance(expected, dict) else None
            in_exp = None
            if isinstance(exp, dict) and isinstance(exp.get("range"), list) and len(exp["range"]) == 2:
                in_exp = bool(exp["range"][0] <= med[m] <= exp["range"][1])
                if not in_exp:
                    out_of_range.append(m)
            eg = ((b["median"] - (exp["range"][0] + exp["range"][1]) / 2) * sgn
                  if b and isinstance(exp, dict) and isinstance(exp.get("range"), list) and len(exp["range"]) == 2 else None)
            calib = gain / eg if (gain is not None and eg) else None
            confirmed = (b is None) or ((med[m] < b["lo"]) if sgn > 0 else (med[m] > b["hi"]))
            regressed = (b is not None) and ((med[m] > b["hi"]) if sgn > 0 else (med[m] < b["lo"]))
            reg.run("UPDATE scores SET vs_champion=?, gain=?, calib=?, in_expected=?, confirmed=?, regressed=? "
                    "WHERE trial_id=? AND run_id=? AND scope='work_point' AND metric=?",
                    (gain / b["median"] * 100) if (gain is not None and b["median"]) else None, gain, calib,
                    None if in_exp is None else int(in_exp), int(confirmed), int(regressed), key, run_id, m)
            if b:
                base_med[m] = b["median"]
            if b and m == primary and not confirmed and not require_full:
                reasons.append("primary_unconfirmed")
            if b and m != primary and regressed:
                reasons.append("regressed:%s" % m)
        # SLA 只在终验卡。日常实验按相对改进和护栏判，不因为还没达标就一票否决。
        if trial["kind"] == "final":
            for m in _sla_violations(c, med):
                reasons.append("sla:%s" % m)
        crits = criteria if criteria is not None else (card.get("acceptance") or [])
        for i, crit in enumerate(crits):
            ok, note = eval_criterion(crit, med, base_med) if isinstance(crit, dict) else (False, "验收标准不是映射")
            acceptance.append({"i": i, "ok": ok, "note": note})
            if not ok:
                reasons.append("acceptance:%d" % i)
    eligible = bool(med) and not reasons and not errors
    reg.run("INSERT INTO eligibility(trial_id, run_id, eligible, reasons, acceptance, sla) VALUES(?,?,?,?,?,?)",
            key, run_id, int(eligible), jdump(reasons + errors), jdump(acceptance),
            jdump({m: med.get(m) for m in c["goal"]["sla"]}) if med else None)
    reg.log("engine", "scored", key, {"run_id": run_id, "ok": not errors, "eligible": eligible,
                                      "reasons": reasons + errors, "minutes": round(minutes, 2)})
    return {"ok": not errors, "errors": errors, "gates": gate_rows, "eligible": eligible, "reasons": reasons,
            "medians": med, "work_point": work_point, "sla_missed": sla_missed, "run_id": run_id,
            "minutes": round(minutes, 2), "out_of_range": out_of_range, "acceptance": acceptance}
