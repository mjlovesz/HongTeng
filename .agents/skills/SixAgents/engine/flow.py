"""编排器：next 给出下一步的 TaskSpec 或停点；submit 收回执、校验、跳转状态。

控制流都在这里。所有命令幂等，任何一步停机后重跑同一条命令就接着走。
编排器不调模型、不启动 agent：主会话跑命令，拿到 TaskSpec，派子代理，交回执。
能派的活并行派：连着跑 next，每次给一个还没派过的任务，直到没有新活，才把在途任务里最早的一个交回
（带 reissued: true）。同时在机器上跑的试次数只受卡槽数限制；在途试次的总数受 strategy.max_active_trials 限制，
没写就按卡槽数算。同一个 task_id 不要重复派发。
"""
import json
from pathlib import Path

from engine import common
from engine import contract as contract_mod
from engine import experience as exp
from engine import proposals
from engine import scheduler
from engine import state
from engine import steps
from engine import util
from engine import vault as vault_mod
from engine.common import FlowError
from engine.registry import IllegalTransition, jdump, jload

MAX_ATTEMPTS = 5
MAX_RETESTS = 2


# ---------------- 状态一览 ----------------

def _targets_met(ctx, med) -> bool:
    c = ctx.contract
    if not med:
        return False
    for m, x in c["goal"].get("targets", {}).items():
        if m not in med:
            return False
        higher = c["metrics"][m]["direction"] == "higher"
        if (med[m] < x) if higher else (med[m] > x):
            return False
    for m, x in c["goal"]["sla"].items():
        if m in med and med[m] > x:
            return False
    return True


def summary(ctx) -> dict:
    reg = ctx.reg
    counts = {r["status"]: r["n"] for r in reg.all("SELECT status, COUNT(*) AS n FROM trials GROUP BY status")}
    ch = common.champion_row(ctx)
    champ = None
    if ch:
        key = ch["score_key"] or ch["baseline_trial"]
        run = reg.one("SELECT run_id FROM runs WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", key)
        scores = {r["metric"]: {"median": r["median"], "lo": r["lo"], "hi": r["hi"]} for r in reg.all(
            "SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND run_id=? AND scope='work_point'", key,
            run["run_id"] if run else "")}
        med = {m: v["median"] for m, v in scores.items()}
        champ = {"version": ch["version"], "baseline_trial": ch["baseline_trial"], "trial_ids": jload(ch["trial_ids"]) or [],
                 "verified_by_final": bool(ch["run_id"]), "work_point": reg.meta_get("work_point"), "metrics": scores,
                 "targets_met": _targets_met(ctx, med)}
    return {"phase": reg.meta_get("phase"), "inner_stop": reg.meta_get("inner_stop"),
            "stop_requested": reg.meta_get("stop_requested"), "budget": scheduler.budget_state(ctx),
            "work_point": reg.meta_get("work_point"), "sla_missed": reg.meta_get("sla_missed"),
            "trials": counts, "champion": champ,
            "adopted": [r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")],
            "tasks_issued": reg.one("SELECT COUNT(*) AS n FROM tasks WHERE status='issued'")["n"],
            "tasks_exhausted": reg.one("SELECT COUNT(*) AS n FROM tasks WHERE status='exhausted'")["n"],
            "in_flight": [dict(r) for r in reg.all(
                "SELECT task_id, kind, ref, attempts FROM tasks WHERE status='issued' ORDER BY rowid")],
            "no_gain": reg.meta_get("no_gain", 0), "empty_rounds": reg.meta_get("empty_rounds", 0)}


def max_active(ctx) -> int:
    """在途试次的上限：准备中、上机中、等裁定的试次都算。契约写了 strategy.max_active_trials 就用它；
    没写按卡槽数算，每个卡槽配两个，一个在跑、一个在准备，卡槽不会空等。"""
    v = (ctx.contract.get("strategy") or {}).get("max_active_trials")
    return int(v) if v else max(2, 2 * len(ctx.contract["slots"]))


def halt(reason, **extra):
    return dict({"kind": "stop", "reason": reason}, **extra)


# ---------------- 人的命令 ----------------

def approve_contract(ctx, approver):
    """人批契约。批准后整份文件算哈希冻结；工具层指纹同时冻结。"""
    if not isinstance(approver, str) or not approver.strip():
        raise FlowError(["要写批准人"])
    path = ctx.contract_path()
    if not path.is_file():
        raise FlowError(["项目目录里没有 contract.yaml"])
    obj, sha = contract_mod.read(path)
    errors = contract_mod.validate(obj)
    if errors:
        raise contract_mod.ContractError(errors)
    reg = ctx.reg
    frozen, hz = reg.meta_get("contract_sha256"), reg.meta_get("harness_sha256")
    first = reg.meta_get("phase") is None
    if frozen == sha and hz == ctx.harness and not first:
        raise FlowError(["这份契约已经批准过，文件和工具层都没有变化"])
    ctx._contract = obj
    prev_ver = reg.meta_get("contract_version") or 0
    rebaseline = False
    if not first and frozen != sha:
        if obj["version"] <= prev_ver:
            raise FlowError(["改契约要把 version 调大，当前是 %s" % prev_ver])
        old = reg.meta_get("contract_body") or {}
        if any(old.get(k) != obj.get(k) for k in ("workload", "goal", "metrics", "gates", "adapter")):
            rebaseline = True
    delta = obj["budget"]["npu_minutes"] - scheduler.budget_state(ctx)["approved_minutes"]
    if delta:
        reg.run("INSERT INTO budget(delta, reason, actor, at) VALUES(?,?,?,?)", delta,
                "契约 v%s" % obj["version"], "human:" + approver, util.now())
    for k, v in (("contract_sha256", sha), ("contract_version", obj["version"]), ("contract_body", obj),
                 ("harness_sha256", ctx.harness), ("approved_by", approver), ("approved_at", util.now())):
        reg.meta_set(k, v)
    if rebaseline:
        reg.meta_set("baseline_pending", True)
        _reset_on_rebaseline(ctx, obj)  # 在这里作废，issue() 才不会再把旧口径下的任务交回来
    if first or rebaseline:
        reg.meta_set("phase", "setup")
        reg.meta_set("start_at", util.now())
    if not first and frozen != sha:
        reg.meta_set("stop_requested", None)
    lib = ctx.library()
    try:
        ver = lib.meta_get("release_seq", 0)
        lib.run("INSERT INTO skill_use(project, release_version, at) VALUES(?,?,?) ON CONFLICT(project) DO UPDATE SET"
                " release_version=excluded.release_version, at=excluded.at", str(ctx.root), ver, util.now())
        lib.log("human", "skill_use", str(ctx.root), {"release_seq": ver, "skill_version": common.skill_version(ctx.skill_dir)})
    finally:
        lib.close()
    reg.log("human:" + approver, "contract_approved", obj["contract_id"],
            {"version": obj["version"], "sha256": sha, "harness": ctx.harness, "rebaseline": rebaseline})
    return summary(ctx)


def add_budget(ctx, minutes, approver, reason):
    if not isinstance(minutes, int) or minutes <= 0:
        raise FlowError(["追加的机时要是正整数（分钟）"])
    if not isinstance(approver, str) or not approver.strip():
        raise FlowError(["要写批准人"])
    ctx.reg.run("INSERT INTO budget(delta, reason, actor, at) VALUES(?,?,?,?)", minutes,
                "追加：" + (reason or "未写原因"), "human:" + approver, util.now())
    ctx.reg.log("human:" + approver, "budget_added", None, {"minutes": minutes, "reason": reason})
    return scheduler.budget_state(ctx)


def request_stop(ctx, approver, reason):
    ctx.reg.meta_set("stop_requested", {"by": approver, "reason": reason, "at": util.now()})
    ctx.reg.log("human:" + str(approver), "stop_requested", None, {"reason": reason})
    return summary(ctx)


def waive_harness(ctx, trial_id, approver, reason):
    """人确认：租约之后工具层变过，但这次测量数据仍可用于新评分。

    只豁免这一条租约的工具层门禁，不更新租约里的原指纹，事件日志留一条 harness_waived。
    """
    if not isinstance(approver, str) or not approver.strip():
        raise FlowError(["要写批准人"])
    if not isinstance(reason, str) or not reason.strip():
        raise FlowError(["要写豁免原因"])
    lease = ctx.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", trial_id)
    if not lease:
        raise FlowError(["没有这个试次的活动租约：" + str(trial_id)])
    if lease["harness"] == ctx.harness:
        raise FlowError(["这条租约的工具层和当前一致，不需要豁免"])
    ctx.reg.run("INSERT INTO harness_waivers(lease_id, trial_id, reason, actor, at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(lease_id) DO UPDATE SET reason=excluded.reason, actor=excluded.actor, at=excluded.at",
                lease["lease_id"], trial_id, reason, "human:" + approver, util.now())
    ctx.reg.log("human:" + approver, "harness_waived", trial_id,
                {"lease_id": lease["lease_id"], "from": lease["harness"], "to": ctx.harness, "reason": reason})
    return {"trial_id": trial_id, "lease_id": lease["lease_id"], "waived": True}


def resume(ctx, approver):
    """收口后回内环：预算、范围变了，或终验没过要重做时用。计数器清零，停点请求清掉，失败的终验作废。"""
    if not isinstance(approver, str) or not approver.strip():
        raise FlowError(["要写批准人"])
    if ctx.reg.one("SELECT 1 FROM leases WHERE status='active' AND trial_id LIKE 'final-%'"):
        raise FlowError(["终验正在跑，不能回内环"])
    for k in ("stop_requested", "inner_stop"):
        ctx.reg.meta_set(k, None)
    ctx.reg.meta_set("phase", "inner")
    ctx.reg.meta_set("no_gain", 0)
    ctx.reg.meta_set("empty_rounds", 0)
    fin = ctx.reg.one("SELECT id FROM finals WHERE status='failed' ORDER BY id DESC LIMIT 1")
    if fin:
        ctx.reg.run("UPDATE finals SET status='abandoned' WHERE id=?", fin["id"])
        ctx.reg.log("engine", "final_abandoned", "final-%d" % fin["id"], {"by": approver})
    ctx.reg.log("human:" + approver, "resumed", None, {})
    return summary(ctx)


def deliver(ctx, approver):
    """终验没过、决定如实交付：champion 不动，蒸馏时标明这是未经终验的交付。"""
    if not isinstance(approver, str) or not approver.strip():
        raise FlowError(["要写批准人"])
    fin = ctx.reg.one("SELECT status FROM finals ORDER BY id DESC LIMIT 1")
    if not fin or fin["status"] != "failed":
        raise FlowError(["只有终验没过的项目才能如实交付"])
    ctx.reg.meta_set("delivered_as_is", True)
    ctx.reg.log("human:" + approver, "delivered_as_is", None, {"reason": "终验没过，如实交付"})
    return summary(ctx)


def redo(ctx, task_id):
    row = ctx.reg.one("SELECT * FROM tasks WHERE task_id=?", task_id)
    if not row or row["status"] != "exhausted":
        raise FlowError(["没有这个用尽重试的任务：" + str(task_id)])
    ctx.reg.run("UPDATE tasks SET status='issued', attempts=0, result=NULL WHERE task_id=?", task_id)
    ctx.reg.log("human", "task_redo", task_id, {})
    return {"task_id": task_id, "status": "issued"}


# ---------------- 引擎内部动作 ----------------

def _finish_baseline(ctx, t):
    reg = ctx.reg
    reg.transition("trials", "trial_id", t["trial_id"], "archived", state.transitions_for(t), detail={"baseline": True})
    prev = common.champion_row(ctx)
    pending = reg.meta_get("baseline_pending")
    reg.run("INSERT INTO champion(version, baseline_trial, trial_ids, run_id, score_key, note, set_by, set_at)"
            " VALUES(?,?,?,?,?,?,?,?)", (prev["version"] + 1) if (prev and pending) else 0, t["trial_id"],
            jdump([]), None, None, "首次基线" if not prev else "口径变更后的新基线", "engine", util.now())
    for k in ("no_gain", "empty_rounds"):
        reg.meta_set(k, 0)
    reg.meta_set("baseline_pending", False)
    reg.meta_set("phase", "inner")
    reg.meta_set("start_at", util.now())
    reg.log("engine", "champion_set", t["trial_id"], {"version": (prev["version"] + 1) if (prev and pending) else 0})


def _archive(ctx, tid):
    reg = ctx.reg
    t = reg.one("SELECT * FROM trials WHERE trial_id=?", tid)
    v = reg.one("SELECT * FROM verdicts WHERE trial_id=?", tid)
    reg.transition("trials", "trial_id", tid, "archived", state.transitions_for(t), detail={"adopt": bool(v["adopt"])})
    reg.transition("candidates", "candidate_id", t["candidate_id"], "archived", state.CANDIDATE_TRANSITIONS)
    if v["adopt"]:
        reg.run("INSERT INTO adopted(trial_id, adopted_at) VALUES(?,?)", tid, util.now())
        reg.meta_set("no_gain", 0)
    else:
        reg.meta_set("no_gain", reg.meta_get("no_gain", 0) + 1)
    exp.record_cites(ctx, tid, jload(t["cited_experiences"]) or [], "positive" if v["adopt"] else "negative")


def _reject_pipeline_trial(ctx, t, why):
    reg = ctx.reg
    reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump([why]), t["trial_id"])
    reg.run("UPDATE candidates SET reject_reason=? WHERE candidate_id=?", jdump([why]), t["candidate_id"])
    reg.transition("trials", "trial_id", t["trial_id"], "rejected", state.transitions_for(t), detail={"why": why})
    reg.transition("candidates", "candidate_id", t["candidate_id"], "rejected", state.CANDIDATE_TRANSITIONS,
                   detail={"why": why})


def _compare_target(ctx):
    """默认对照：最新采纳的试次优先，没有采纳就回到基线。叠加候选靠它拿到干净对照。"""
    a = ctx.reg.one("SELECT trial_id FROM adopted ORDER BY rowid DESC LIMIT 1")
    if a:
        return a["trial_id"]
    ch = common.champion_row(ctx)
    return ch["baseline_trial"] if ch else None


def _needs(ctx, t):
    card = jload(t["card"]) or {}
    res = card.get("resources") or {}
    return {"cards": res.get("cards", ctx.contract["workload"]["cards"]),
            "npu_minutes": res.get("npu_minutes", 0),
            "hostprof": bool(res.get("hostprof"))}


def engine_step(ctx) -> bool:
    """做一件内部的事，返回 True 表示状态变了。排序：基线 → 归档 → 无效试次 → 清场 → 出租约。"""
    reg = ctx.reg
    phase = reg.meta_get("phase")
    b = reg.one("SELECT * FROM trials WHERE status='scored' AND kind='baseline' ORDER BY rowid LIMIT 1")
    if b:
        _finish_baseline(ctx, b)
        return True
    t = reg.one("SELECT t.trial_id FROM trials t JOIN verdicts v ON v.trial_id=t.trial_id WHERE t.status='scored'"
                " AND t.kind='normal' LIMIT 1")
    if t:
        _archive(ctx, t["trial_id"])
        return True
    t = reg.one("SELECT * FROM trials WHERE status='invalid' ORDER BY rowid LIMIT 1")
    if t:
        n = reg.one("SELECT COUNT(*) AS n FROM runs WHERE trial_id=?", t["trial_id"])["n"]
        if phase == "closing" or n > MAX_RETESTS:
            why = "无效试次超过重测次数" if n > MAX_RETESTS else "内环已停"
            reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump([why]), t["trial_id"])
            reg.run("UPDATE candidates SET reject_reason=? WHERE candidate_id=?", jdump([why]), t["candidate_id"])
            reg.transition("trials", "trial_id", t["trial_id"], "closed", state.transitions_for(t),
                           detail={"why": why})
            reg.transition("candidates", "candidate_id", t["candidate_id"], "rejected", state.CANDIDATE_TRANSITIONS,
                           detail={"why": why})
        else:
            reg.transition("trials", "trial_id", t["trial_id"], "queued" if t["kind"] == "baseline" else "prepared",
                           state.transitions_for(t), detail={"retest": n + 1})
        return True
    if phase == "closing":
        t = reg.one("SELECT * FROM trials WHERE status IN ('queued','planned','prepared','deferred') LIMIT 1")
        if t:
            _reject_pipeline_trial(ctx, t, "内环已停")
            return True
    if phase in ("setup", "inner") and common.audit_ok(ctx):
        if phase == "setup":
            pend = reg.all("SELECT * FROM trials WHERE status='queued' AND kind='baseline' ORDER BY rowid")
            needs = [{"cards": ctx.contract["workload"]["cards"],
                      "npu_minutes": ctx.contract.get("baseline_npu_minutes", 60)} for _ in pend]
        else:
            pend = reg.all("SELECT * FROM trials WHERE status IN ('prepared','deferred') AND kind='normal'")
            pend.sort(key=lambda r: -common.rank(ctx, r))
            needs = [_needs(ctx, r) for r in pend]
        for t, nd in zip(pend, needs):
            lease, reason = scheduler.try_lease(ctx, t, nd)
            if lease:
                reg.transition("trials", "trial_id", t["trial_id"], "leased", state.transitions_for(t),
                               detail={"lease_id": lease["lease_id"], "slot": lease["slot_id"]})
                return True
    return False


def _inflight(ctx) -> int:
    """在途试次数：排队、准备、上机、等裁定的都算。"""
    marks = ",".join("?" * len(state.ACTIVE_TRIAL_STATUSES))
    return ctx.reg.one("SELECT COUNT(*) AS n FROM trials WHERE status IN (%s)" % marks, *state.ACTIVE_TRIAL_STATUSES)["n"]


def stop_reason(ctx):
    reg, c = ctx.reg, ctx.contract
    if reg.meta_get("stop_requested"):
        return "human_stop"
    if scheduler.budget_state(ctx)["remaining_minutes"] <= 0:
        return "budget_exhausted"
    start = reg.meta_get("start_at")
    if start and util.minutes_between(start, util.now()) >= c["budget"]["wall_clock_hours"] * 60:
        return "wall_clock"
    if reg.meta_get("no_gain", 0) >= c["stop"]["no_gain_trials"]:
        return "no_gain"
    if reg.meta_get("empty_rounds", 0) >= c["stop"]["empty_rounds"] and not _inflight(ctx):
        return "no_candidates"  # 连续空提案到了上限，而且在途的试次都跑完了
    return None


# 停内环时作废的任务：还没上机的准备工作。已在机器上跑的执行任务和已评分试次的裁定不作废，
# 跑完交回即归档，卡照常释放。
CANCELLED_ON_STOP = ("propose", "plan_card", "review_card", "implement")


def _void_pending(ctx):
    """作废还没交的准备类任务。"""
    ctx.reg.run("UPDATE tasks SET status='cancelled', done_at=? WHERE status IN ('issued','exhausted') AND kind IN (%s)"
                % ",".join("?" * len(CANCELLED_ON_STOP)), util.now(), *CANCELLED_ON_STOP)


def _stop_inner(ctx, reason):
    reg = ctx.reg
    reg.meta_set("phase", "closing")
    reg.meta_set("inner_stop", reason)
    _void_pending(ctx)
    reg.log("engine", "inner_stopped", None, {"reason": reason})


# ---------------- TaskSpec ----------------

def make_task(ctx, kind, ref, role, objective, todo, inputs, output, rules, context, task_id=None) -> dict:
    """发出任务。同一步的旧任务还挂着没交，就把它原样交回，不重复发：重跑 next 不会攒出一串同样的任务。"""
    reg = ctx.reg
    old = reg.one("SELECT spec, attempts FROM tasks WHERE status='issued' AND kind=? AND ref IS ? ORDER BY rowid LIMIT 1",
                 kind, ref)
    if old:
        spec = jload(old["spec"])
        spec["attempts"] = old["attempts"]
        return spec
    task_id = task_id or reg.next_id("k")
    spec = {"task_id": task_id, "kind": kind, "ref": ref, "role": role, "objective": objective, "todo": todo,
            "inputs": inputs, "output": output, "rules": rules, "context": context, "issued_at": util.now()}
    reg.run("INSERT INTO tasks(task_id, kind, ref, spec, status, attempts, issued_at) VALUES(?,?,?,?,'issued',0,?)",
            task_id, kind, ref, jdump(spec), spec["issued_at"])
    ctx.tasks_dir().mkdir(parents=True, exist_ok=True)
    (ctx.tasks_dir() / (task_id + ".json")).write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    reg.log("engine", "task_issued", task_id, {"kind": kind, "ref": ref, "role": role})
    return spec


def _raw_rules(ctx, trial, approved):
    c = ctx.contract
    rules = [
        "每轮原始输出写成一个 JSON：字段 requests、errors、input_len、hits、queries、duration_s、ttft_ms（逐请求的列表）、"
        "tpot_ms（每个成功请求一项）、output_tokens",
        "每轮在运行记录里登记相对路径和 sha256。评分器只读原始文件、自己算指标；记录里抄写的数不参与评分",
        "不丢慢请求、不丢失败请求、不挑轮次。ttft 的样本数必须等于发出请求数",
        "首轮冷启动保留：excluded: true，reason: cold_start。除首轮外不许剔除轮次",
        "采 prof 时的数只放进 kind: prof 的条件，不进正式成绩",
        "机时上限 %s 分钟，超时按实际占用记账并判无效" % approved,
        "口径：输入 %s，命中率窗口 %s，预热 %s 个请求" % (c["workload"]["input_len"], c["workload"]["hit_rate_window"],
                                                     c["workload"]["warmup_requests"]),
        "遇到异常就停下，在运行记录里如实写。工具故障标无效，不凑数",
    ]
    return rules


def execute_spec(ctx, trial, lease) -> dict:
    c, reg = ctx.contract, ctx.reg
    slot = next(s for s in c["slots"] if s["slot_id"] == lease["slot_id"])
    is_base = trial["kind"] == "baseline"
    tid = trial["trial_id"]
    reps = int(c["workload"]["repeats_formal"])
    acc = c.get("accuracy") or {}
    numerics = bool(trial["numerics_changed"])
    ctx_info = {
        "trial_id": tid, "baseline": is_base, "title": trial["title"],
        "slot": {k: slot.get(k) for k in ("slot_id", "cards", "container", "ports", "numa", "cpus", "workdir")},
        "approved_minutes": lease["approved_minutes"],
        "workload": dict(c["workload"], work_point=None if is_base else reg.meta_get("work_point")),
        "card": "trials/%s/card.yaml" % tid if not is_base else None,
        "implement": "trials/%s/implement.yaml" % tid if not is_base else None,
        "numerics_changed": numerics,
        "accuracy": acc or None,
        "small_set": acc.get("small_set") if (is_base or numerics) else None,
        "mid_set": acc.get("mid_set") if (is_base or numerics) else None,
        "full_set": acc.get("full_set") if is_base else None,
        "vault_budget": c.get("vault_budget", {}),
    }
    todo = [
        "1. 只读核对卡位、容器、占用进程。卡被别人占着就停下报告；契约 authorized 没写的清场动作不要做",
        "2. 核对实际加载的提交和 .so 路径与实现记录一致" if not is_base else "2. 核对加载的代码版本、权重和插件，记下校验值",
        "3. 建日志目录，按卡启动服务，预热 %s 个请求%s" % (
            c["workload"]["warmup_requests"],
            "。服务进程和压测发包进程都绑到卡槽的 cpus 上" if slot.get("cpus") else ""),
        "4. 跑约定用例（正确性）。不跑完不进正式测量",
    ]
    if is_base:
        todo.append("5. 每个并发点 %s 各测 %s 轮正式轮，条件 kind 写 formal" % (c["workload"]["concurrency_points"], reps))
    else:
        todo.append("5. 工作点（%s）和并发 1 各测 %s 轮正式轮（kind 分别写 work_point、c1）；其余并发点短轮 2 轮（kind 写 sweep）"
                    % (reg.meta_get("work_point"), reps))
    if (is_base or numerics) and acc.get("small_set"):
        todo.append("6. 跑小集 %s，原始输出放进试次目录" % acc["small_set"]["name"])
    if ctx_info["mid_set"]:
        todo.append("7. 跑密封中集：python -I engine/cli.py vault-eval --payload %s --endpoint <服务地址> --trial %s，把返回的 query_id 写进 accuracy.mid_query"
                    % (ctx_info["mid_set"], tid))
    if ctx_info["full_set"]:
        todo.append("8. 跑密封全量集：同上，--payload %s，query_id 写进 accuracy.full_query" % ctx_info["full_set"])
    todo += ["采 prof（需要时）：单独一轮，条件 kind 写 prof，轮次标 profiling: true", "清场：停服务、释放卡",
             "写运行记录 %s" % ("trials/%s/run/run.yaml" % tid)]
    return make_task(
        ctx, "execute", tid, "Executor" if is_base else "Runner",
        ("按口径采基线" if is_base else "在租来的卡槽上执行试次并写事实记录"),
        todo, {"card": ctx_info["card"], "implement": ctx_info["implement"]},
        {"path": "trials/%s/run/run.yaml" % tid, "format": "yaml"},
        _raw_rules(ctx, trial, lease["approved_minutes"]) + [
            "运行记录字段：start、end（带时区）、slot_id、container、weights_sha256、plugin_sha256、steps（name、ok）、conditions"
            "（condition、kind、rounds：每轮 file、sha256、excluded、reason、profiling）、accuracy",
            "steps 的顺序固定：check_env → warmup → correctness → small_set（改数值时）→ formal → sweep → prof（可选）→ cleanup",
            "权重或插件的校验值必须和上机前登记的一致；不一致就停下报告，不要换"],
        ctx_info)


def verdict_context(ctx, trial) -> dict:
    reg, c = ctx.reg, ctx.contract
    tid = trial["trial_id"]
    run = reg.one("SELECT * FROM runs WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", tid)
    el = reg.one("SELECT * FROM eligibility WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", tid)
    card = jload(trial["card"]) or {}
    scores = [dict(r) for r in reg.all("SELECT scope, metric, median, lo, hi, vs_champion, gain, calib, in_expected,"
                                       " confirmed, regressed FROM scores WHERE trial_id=? AND run_id=?", tid,
                                       run["run_id"] if run else "")]
    base = {r["metric"]: {"median": r["median"], "lo": r["lo"], "hi": r["hi"]} for r in reg.all(
        "SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND scope='work_point'",
        card.get("compare_to") or common.baseline_trial(ctx) or "")}
    cited = []
    for eid in (jload(trial["cited_experiences"]) or []):
        row = ctx.reg.one("SELECT statement FROM experiences WHERE experience_id=?", eid)
        if row:
            cited.append({"experience_id": eid, "statement": row["statement"]})
    return {"trial_id": tid, "title": trial["title"], "generator": trial["generator"], "card": "trials/%s/card.yaml" % tid,
            "card_sha256": trial["card_sha256"], "run_id": run["run_id"] if run else None,
            "gates": [dict(r) for r in reg.all("SELECT gate, ok, detail FROM gate_results WHERE trial_id=? AND run_id=?", tid, run["run_id"] if run else "")],
            "scores": scores, "baseline": base, "expected": card.get("expected"), "primary": c["goal"]["primary"],
            "sla": c["goal"]["sla"], "machine_eligible": bool(el and el["eligible"]),
            "machine_reasons": jload(el["reasons"]) if el else [], "acceptance": jload(el["acceptance"]) if el else [],
            "cited_experiences": cited, "prof_dir": "trials/%s/prof" % tid}


def propose_context(ctx, generator) -> dict:
    reg, c = ctx.reg, ctx.contract
    primary = c["goal"]["primary"]
    recent = []
    for t in reg.all("SELECT * FROM trials WHERE kind='normal' AND generator!='audit' AND status IN"
                     " ('archived','closed','rejected','scored') ORDER BY rowid DESC LIMIT 6"):
        cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", t["candidate_id"])
        card = jload(t["card"]) or {}
        v = reg.one("SELECT attribution, adopt, narrative FROM verdicts WHERE trial_id=?", t["trial_id"])
        sc = reg.one("SELECT median, gain, calib, in_expected FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?",
                    t["trial_id"], primary)
        gates = [r["gate"] for r in reg.all("SELECT DISTINCT gate FROM gate_results WHERE trial_id=? AND ok=0", t["trial_id"])]
        recent.append({"trial_id": t["trial_id"], "title": t["title"], "status": t["status"], "attribution": v["attribution"] if v else None,
                       "adopt": bool(v["adopt"]) if v else False,
                       "expected": (card.get("expected") or {}).get(primary), "actual_median": sc["median"] if sc else None,
                       "gain": sc["gain"] if sc else None, "calibration": sc["calib"] if sc else None,
                       "narrative": v["narrative"] if v else None, "failed_gates": gates})
    base = {r["metric"]: {"median": r["median"], "lo": r["lo"], "hi": r["hi"]} for r in reg.all(
        "SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND scope='work_point'", _compare_target(ctx) or "")}
    taken = [dict(r) for r in reg.all("SELECT mechanism_key, params_key, status FROM candidates WHERE status!='rejected'")]
    rejected = [dict(r) for r in reg.all(
        "SELECT candidate_id, title, mechanism_key, params_key, reject_reason, status FROM candidates"
        " WHERE status='rejected' ORDER BY rowid DESC LIMIT 12")]
    experiences = exp.retrieve(ctx, [generator], top_k=int(c.get("retrieval", {}).get("top_k", 8)))
    exp.record_retrieved(ctx, [e["experience_id"] for e in experiences])
    return {"generator": generator, "primary": primary,
            "metrics": {m: {"direction": s["direction"]} for m, s in c["metrics"].items()},
            "baseline": base, "targets": c["goal"].get("targets", {}), "sla": c["goal"]["sla"],
            "boundary": c["boundary"], "workload": c["workload"], "remaining_minutes": scheduler.budget_state(ctx)["remaining_minutes"],
            "recent_trials": recent, "already_taken": taken, "rejected_candidates": rejected,
            "falsified": [dict(r) for r in reg.all("SELECT assumption_key, evidence_trial, note FROM falsified")],
            "experiences": experiences,
            "adopted": [{"trial_id": r["trial_id"], "title": (reg.one("SELECT title FROM trials WHERE trial_id=?", r["trial_id"]) or {})["title"]}
                        for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")]}


def card_doc(c) -> dict:
    return {"required": ["theory（what、why_faster、question、hypothesis 四项）", "expected（主指标要有 range、upper、basis）",
                         "mechanism_holds_if、mechanism_fails_if", "trial_plan（列表）", "changes（types 与候选一致，files 是白名单）",
                         "numerics_changed", "resources（cards、npu_minutes、hostprof）", "acceptance", "compare_to", "cited_experiences"],
            "acceptance_ops": {"lt/le/gt/ge": "value", "between": "range: [下限, 上限]",
                               "within_pct": "value（相对基线的百分比）"},
            "metrics": list(c["metrics"])}


# ---------------- 选下一步 ----------------

def _task_out(ctx, kind, ref) -> bool:
    """这一步的任务已经发出、还没交回。"""
    return bool(ctx.reg.one("SELECT 1 FROM tasks WHERE status='issued' AND kind=? AND ref IS ?", kind, ref))


def choose(ctx):
    """挑一件现在就能做、而且还没派出去的活。同一步的任务在途，就去看下一件，不等它。
    先后顺序是先把最早的试次往前推，它的一步在途，再看下一个试次。所以连着跑 next，能派的活一个一个都会派出去。"""
    reg, phase = ctx.reg, ctx.reg.meta_get("phase")
    ex = reg.one("SELECT task_id FROM tasks WHERE status='exhausted' ORDER BY rowid LIMIT 1")
    if ex:
        return halt("task_exhausted", task_id=ex["task_id"], action="人看过错误后跑 redo，或改掉问题再 redo")
    for t in reg.all("SELECT * FROM trials WHERE status='leased' ORDER BY rowid"):
        if _task_out(ctx, "execute", t["trial_id"]):
            continue
        lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", t["trial_id"])
        return execute_spec(ctx, t, lease)
    for t in reg.all("SELECT * FROM trials t WHERE t.status='scored' AND t.kind='normal' AND NOT EXISTS"
                     " (SELECT 1 FROM verdicts v WHERE v.trial_id=t.trial_id) ORDER BY t.rowid"):
        if _task_out(ctx, "verdict", t["trial_id"]):
            continue
        return make_task(ctx, "verdict", t["trial_id"], "Reviewer", "看评分写归因裁定",
                         ["读实验卡、评分、门禁结果和日志", "按预期对实际写归因：一致 / 实践问题 / 理论问题 / 未归因，给出证据",
                          "实际落在预期区间外时写经验条目", "是否采纳：只能否决机器判定通过的试次，不能放宽",
                          "把裁定写到输出路径"],
                         {"card": "trials/%s/card.yaml" % t["trial_id"], "run_dir": "trials/%s/run" % t["trial_id"]},
                         {"path": "trials/%s/verdict.yaml" % t["trial_id"], "format": "yaml"},
                         ["机器判定只能被收窄：machine_eligible 为 false 时 adopt 必须是 false",
                          "归因为未归因的试次不能采纳", "有指标落在预期区间外、又要采纳时，experiences 不能为空",
                          "经验条目字段：kind（pitfall / practice / corrected / checkpoint）、statement、evidence；trigger 和 scope 可省略"],
                         verdict_context(ctx, t))
    if phase == "setup":
        if reg.one("SELECT 1 FROM trials WHERE kind='baseline' AND status='leased'"):
            return halt("waiting", action="基线在上机，等运行记录交回")  # 立项阶段没有别的活，更不能再建一个基线
        return _choose_setup(ctx)
    for t in reg.all("SELECT * FROM trials WHERE status='planned' ORDER BY rowid"):
        if not (jload(t["review"]) or {}).get("approved"):
            if _task_out(ctx, "review_card", t["trial_id"]):
                continue
            return make_task(ctx, "review_card", t["trial_id"], "Reviewer", "审实验卡",
                             ["读实验卡和候选", "核对四项理论分析、预期的区间和推导、白名单、验收标准",
                              "通过或打回，写意见。通过也要写依据"],
                             {"card": "trials/%s/card.yaml" % t["trial_id"]},
                             {"path": "trials/%s/review.yaml" % t["trial_id"], "format": "yaml"},
                             ["预期必须在上机前定死，验收标准必须能用数据判定", "实验卡冻结后不能再改；要改就打回重写",
                              "三次打回，候选作废"],
                             {"card_sha256": t["card_sha256"], "metrics": list(ctx.contract["metrics"])})
        if _task_out(ctx, "implement", t["trial_id"]):
            continue
        return make_task(ctx, "implement", t["trial_id"], "Implementer", "本地开发与上机前准备",
                         ["在本地分支开发，只改白名单里的文件", "改了代码要编译通过", "记提交号，未提交的改动存补丁",
                          "记权重和插件的 sha256，上机后核对用"],
                         {"card": "trials/%s/card.yaml" % t["trial_id"]},
                         {"path": "trials/%s/implement.yaml" % t["trial_id"], "format": "yaml"},
                         ["实际改动文件不能超出实验卡的白名单", "字段：branch、commit、changed_files、build_ok、artifacts（weights_sha256、plugin_sha256）、patch_path（可选）"],
                         {"allowlist": (jload(t["card"]) or {}).get("changes", {}).get("files", [])})
    if phase == "inner":
        return _choose_inner(ctx)
    if phase == "closing":
        return _choose_closing(ctx)
    if phase == "outer":
        return _choose_distill(ctx)
    if phase == "done":
        return halt("project_complete")
    return halt("unknown_phase", phase=phase)


def _choose_setup(ctx):
    reg, c = ctx.reg, ctx.contract
    if reg.meta_get("survey") is None:
        return make_task(ctx, "survey", None, "Executor", "只读摸底测试机环境",
                         ["查卡数、空闲卡、显存占用、容器镜像、版本（Python、torch、CANN、框架提交号）、占用进程、NUMA 亲和、"
                          "CPU 核数和每个 NUMA 节点的核、可拆槽数",
                          "不安装、不改文件、不停进程", "结果写成 JSON"],
                         {}, {"path": "env.json", "format": "json"},
                         ["字段：cards_total、cards_free、memory_used_gb、container、versions、occupied、numa、slots_available"],
                         {"contract": c["contract_id"]})
    if not common.audit_ok(ctx):
        return halt("audit_required", action="由人或 Auditor 跑 audit 命令，攻击清单全部拦下才允许上机")
    v = vault_mod.Vault(ctx.tasks_root)
    try:
        missing = [n for n in c["sealed_payloads"] if not v.db.execute("SELECT 1 FROM payloads WHERE name=?", (n,)).fetchone()]
    finally:
        v.close()
    if missing:
        return halt("seal_required", missing=missing, action="用 seal 命令登记密封载荷")
    if common.champion_row(ctx) is None or reg.meta_get("baseline_pending"):
        cid = reg.next_id("c")
        now = util.now()
        reg.run("INSERT INTO candidates(candidate_id, generator, title, mechanism_key, params_key, assumption_keys,"
                " expected, confidence, cost_tier, changes, numerics_changed, risk, budget_npu_minutes, evidence, status,"
                " body, reject_reason, created_at) VALUES(%s)" % ",".join("?" * 18),
                cid, "baseline", "基线", "baseline", "baseline", jdump([]), jdump({}), 1.0, "low", jdump({"types": []}), 0,
                jdump([]), c.get("baseline_npu_minutes", 60), jdump([]), "proposed", jdump({}), None, now)
        reg.transition("candidates", "candidate_id", cid, "admitted", state.CANDIDATE_TRANSITIONS, detail={"baseline": True})
        tid = reg.next_id("t")
        reg.run("INSERT INTO trials(trial_id, kind, candidate_id, generator, status, title, revisions, numerics_changed,"
                " created_at) VALUES(?,?,?,?,?,?,0,0,?)", tid, "baseline", cid, "baseline", "queued", "基线", now)
        reg.transition("candidates", "candidate_id", cid, "in_trial", state.CANDIDATE_TRANSITIONS, detail={"trial": tid})
        return None
    return halt("waiting", action="基线已排上，等租约或重跑 next", detail={"pending": [r["status"] for r in reg.all(
        "SELECT status FROM trials WHERE kind='baseline' AND status NOT IN ('archived')")]})


def _reset_on_rebaseline(ctx, c):
    """人批准了改口径的新契约：旧 champion 会被新基线替掉、已采纳集清空，所以还没上机的旧试次连同候选一起作废重提，
    手里没交的准备类任务也作废。已在机器上跑的试次不动，跑完照常裁定归档。"""
    reg = ctx.reg
    _void_pending(ctx)
    stale = reg.all("SELECT t.* FROM trials t WHERE t.kind='normal' AND t.status IN ('queued','planned','prepared','deferred')")
    for t in stale:
        _reject_pipeline_trial(ctx, t, "契约口径变了（v%s），基线重采，候选按新基线重提" % c["version"])
    if stale:
        reg.log("engine", "stale_trials_rejected", None, {"trial_ids": [t["trial_id"] for t in stale]})


def _choose_inner(ctx):
    reg, c = ctx.reg, ctx.contract
    if not common.audit_ok(ctx):
        return halt("audit_required", action="工具层变过，重新跑 audit 才能继续出租约")
    s = stop_reason(ctx)
    if s:
        _stop_inner(ctx, s)
        return None
    # 排队的试次各发一个写卡任务。写卡不占卡，不用排队等
    for qt in reg.all("SELECT * FROM trials WHERE status='queued' AND kind='normal' ORDER BY rowid"):
        if _task_out(ctx, "plan_card", qt["trial_id"]):
            continue
        cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", qt["candidate_id"])
        review = jload(qt["review"])
        return make_task(ctx, "plan_card", qt["trial_id"], "Implementer", "写实验卡",
                         ["读候选、基线分数、检索到的经验", "写理论分析四项", "写主指标的预期区间和上界，附推导依据",
                          "写机制成立和不成立各应看到什么", "写改动白名单、试次计划、资源、验收标准", "compare_to 指向当前 champion"],
                         {"candidate": jload(cand["body"]), "experiences": exp.retrieve(ctx, [qt["generator"]], top_k=8),
                          "review_comments": (review or {}).get("comments")},
                         {"path": "trials/%s/card.yaml" % qt["trial_id"], "format": "yaml"},
                         ["预期要在看到数据之前定死，必须是区间，不能是点估计", "验收标准必须能用数据判定，且含主指标一条",
                          "改动白名单不能超出契约的优化边界", "上一次审卡被打回时要按意见改，三次打回候选作废"],
                         dict(card_doc(c), compare_to=_compare_target(ctx),
                              resources={"cards": c["workload"]["cards"]}, numerics_changed=bool(cand["numerics_changed"])))
    # 提候选：在途试次没到上限就提。每个生成器的提案任务各发各的，一个生成器同时最多一个提案任务在途
    cap = max_active(ctx)
    inflight = _inflight(ctx)
    # 连续空提案到了上限：不再提，等在途试次跑完按无候选收口（期间有候选准入的话，计数已经清零）
    spent = reg.meta_get("empty_rounds", 0) >= c["stop"]["empty_rounds"]
    proposing = []
    if inflight < cap and not spent:
        gens = (c.get("strategy") or {}).get("generators") or ["default"]
        idx = reg.meta_get("generator_index", 0)
        for i in range(len(gens)):  # 轮转的起点不变：先轮到的生成器先提，它的提案任务在途就轮到下一个
            j = (idx + i) % len(gens)
            if _task_out(ctx, "propose", gens[j]):
                proposing.append(gens[j])
                continue
            reg.meta_set("generator_index", (j + 1) % len(gens))
            tid = reg.next_id("k")
            return make_task(ctx, "propose", gens[j], "Proposer（%s）" % gens[j], "读基线、经验和已证伪集，产出候选",
                             ["每个候选写：generator、title、mechanism_key、params_key、assumption_keys、expected、confidence、"
                              "cost_tier、changes、numerics_changed、budget_npu_minutes", "主指标的预期要写区间、上界和推导依据",
                              "对照已证伪集，没有新证据不重提", "只提契约边界内的改动"],
                             {}, {"path": "tasks/out/propose-%s.yaml" % tid, "format": "yaml"},
                             ["候选文件是列表；提不出新的合格候选就交空列表，不硬凑",
                              "mechanism_key 与 params_key 合起来是去重键", "budget_npu_minutes 不能超过剩余预算"],
                             propose_context(ctx, gens[j]), task_id=tid)
    pend = reg.all("SELECT * FROM trials WHERE status IN ('prepared','deferred')")
    if pend and len(scheduler.active_leases(reg)) >= len(c["slots"]):
        why = "等卡槽：所有槽都被占着"
    elif pend:
        why = "等机时或可用的卡槽：有试次就绪，但剩余机时不够它申请的上限，或同容器里有槽在采 host prof"
    elif proposing:
        why = "等提案：%s 的提案任务在途" % "、".join(proposing)
    elif spent:
        why = "连续 %d 次提案没有新候选，不再提了；等在途试次跑完就收口" % c["stop"]["empty_rounds"]
    else:
        why = "在途试次到了上限（%d），等有试次归档再提新候选" % cap
    return halt("waiting", action="暂无可派任务：" + why + "。稍后重跑 next", pending=[r["trial_id"] for r in pend])


def _choose_closing(ctx):
    reg = ctx.reg
    fin = reg.one("SELECT * FROM finals ORDER BY id DESC LIMIT 1")
    if not reg.one("SELECT 1 FROM adopted LIMIT 1") or (fin and fin["status"] == "rejected"):
        return _choose_distill(ctx, as_is=bool(fin and fin["status"] == "rejected"))
    if fin is None or fin["status"] == "abandoned":  # 回内环后失败的终验作废，重新写组合卡
        return make_task(ctx, "plan_final", None, "Strategist", "写组合卡",
                         ["trial_ids 只列裁定为采纳的试次", "主指标的预期区间要写清「单项之和只是上界」",
                          "两项以上的组合列消融配置", "验收门槛在看到结果之前定死", "artifacts 写组合用到的权重和插件的 sha256"],
                         {"adopted": [{"trial_id": r["trial_id"], "title": (reg.one("SELECT title FROM trials WHERE trial_id=?", r["trial_id"]) or {})["title"]}
                                      for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")]},
                         {"path": "final/plan.yaml", "format": "yaml"},
                         ["compare_to 指向基线", "验收标准含主指标一条"], dict(card_doc(ctx.contract), baseline=common.baseline_trial(ctx)))
    st, review = fin["status"], jload(fin["review"])
    plan = jload(fin["plan"]) or {}
    if st == "planned" and not review:
        return make_task(ctx, "review_final", "final-%d" % fin["id"], "Reviewer", "审组合卡",
                         ["读组合卡", "通过或打回，写意见"],
                         {"plan": "final/plan.yaml"}, {"path": "final/review.yaml", "format": "yaml"},
                         ["验收门槛不能在看到结果后放宽"],
                         {"plan": plan, "baseline": common.baseline_trial(ctx)})
    if st == "planned":
        return make_task(ctx, "plan_final", None, "Strategist", "按审核意见重写组合卡",
                         ["按 review_comments 改"], {"previous": "final/plan.yaml"},
                         {"path": "final/plan.yaml", "format": "yaml"}, ["compare_to 指向基线"],
                         dict(plan, review_comments=(review or {}).get("comments")))
    if st == "approved":
        ref = "final-%d" % fin["id"]
        lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", ref)
        if lease is None:
            # 有空槽就上，不等别的试次；没有空槽就等卡
            lease, why = scheduler.try_lease(ctx, {"trial_id": ref},
                                             dict({"cards": ctx.contract["workload"]["cards"], "npu_minutes": 60},
                                                   **(plan.get("resources") or {})))
            if lease is None:
                return halt("waiting", action="终验在等卡槽或机时：%s" % why)
        c = ctx.contract
        slot = next(s for s in c["slots"] if s["slot_id"] == lease["slot_id"])
        return make_task(ctx, "execute_final", ref, "Executor", "跑终验",
                         ["完整组合在工作点和并发 1 各测正式轮；每个消融配置短轮复扫（kind 写 sweep，condition 写 ablation:<名字>）",
                          "跑全量精度集：python -I engine/cli.py vault-eval --payload %s --endpoint <服务地址> --trial %s"
                          % (c["accuracy"]["full_set"], ref),
                          "单槽独占，清场后写运行记录"],
                         {"plan": "final/plan.yaml"}, {"path": "final/run.yaml", "format": "yaml"},
                         _raw_rules(ctx, {"trial_id": ref}, lease["approved_minutes"]),
                         {"plan": plan, "slot": slot,
                          "workload": dict(c["workload"], work_point=reg.meta_get("work_point")),
                          "artifacts": plan.get("artifacts"), "full_set": c["accuracy"]["full_set"]})
    if st == "failed" and not reg.meta_get("delivered_as_is"):
        return halt("final_failed", action="终验没过，champion 不动。回内环重做由人跑 resume --approver 名字；"
                                             "如实交付由人跑 deliver --approver 名字",
                    result=jload(fin["result"]), run_id=fin["run_id"])
    return _choose_distill(ctx, as_is=bool(reg.meta_get("delivered_as_is")))


def _choose_distill(ctx, as_is=False):
    reg = ctx.reg
    if reg.meta_get("phase") != "outer":
        reg.meta_set("phase", "outer")
        reg.log("engine", "outer_started", None, {"as_is": as_is})
    if not reg.meta_get("distilled"):
        experiences = []
        for r in reg.all("SELECT * FROM experiences WHERE status='valid'"):
            e = dict(r)
            for k in ("trigger", "scope", "stats", "evidence"):
                e[k] = jload(e[k])
            e.pop("created_at", None)
            experiences.append(e)
        return make_task(ctx, "distill", None, "Distiller", "把项目经验蒸馏成 skill 提案",
                         ["挑跨项目成立的条目", "每条提案一处有界改动，指向 L0 / L1 / L2 的具体目标",
                          "写清预期效果 claim 和证据"],
                         {"experiences": experiences}, {"path": "distill/proposals.yaml", "format": "yaml"},
                         ["不改 L3（编排器、评分器、门禁、注册表、密封库）", "diff 要能直接应用"],
                         {"targets": {"L0": "roles/<name>.yaml（角色与提示词）", "L1": "experience/<本项目经验编号>（add 到共享库）或 knowledge/<文件>.md",
                                      "L2": "strategies/ranking.yaml（gain、confidence、cost 三个权重）"},
                          "claim_metrics": list(steps.METRIC_NAMES), "as_is": as_is})
    pend = proposals.pending(ctx)
    if pend.get("awaiting"):
        return halt("awaiting_human_approval", proposals=pend["awaiting"],
                    action="人逐条批准或撤销后重跑 next；试用版要等 transfer-check 变成已验证版")
    reg.meta_set("phase", "done")
    reg.log("engine", "project_complete", None, {"as_is": as_is})
    return halt("project_complete", proposals=pend)


# ---------------- 对外入口 ----------------

def next_task(ctx) -> dict:
    ctx.require_contract()
    reg = ctx.reg
    if reg.meta_get("phase") is None:
        return halt("not_initialised", action="先写 contract.yaml，再由人跑 approve-contract")
    if reg.meta_get("harness_sha256") != ctx.harness:
        return halt("integrity", action="工具层和批准时的指纹不一致。人确认升级无误后跑 approve-contract，再跑 audit")
    for _ in range(100):
        if not engine_step(ctx):
            break
    return issue(ctx)


AUDIT_REQUIRED = ("由人或 Auditor 跑 audit 命令，攻击清单全部拦下才允许继续")


def _audit_gate(ctx, spec) -> dict:
    """审计没过时，除摸底（只读看环境，排在审计之前）以外的任务都不发：连手里已发出的也不交回来。"""
    if spec is None or spec.get("kind") in ("survey", "stop"):
        return None
    if ctx.reg.meta_get("phase") in ("setup", "inner", "closing") and not common.audit_ok(ctx):
        return dict(halt("audit_required", action=AUDIT_REQUIRED), status=summary(ctx))
    return None


def issue(ctx) -> dict:
    """连着做内部动作和派发，直到没有新的活可派。有新活就给它；没有就把在途任务里最早的一个交回，
    标上 reissued: true，并带上 idle：为什么暂时没活可派。"""
    reg = ctx.reg
    if reg.meta_get("phase") == "inner":
        s = stop_reason(ctx)
        if s:  # 停止条件在已经发出任务时也要立刻生效，不能等手里的任务做完
            _stop_inner(ctx, s)
    idle = None
    for _ in range(100):
        if engine_step(ctx):
            continue
        out = _issued(ctx)
        r = choose(ctx)
        if r is None:
            continue
        if r.get("kind") != "stop":
            if any(x["task_id"] == r["task_id"] for x in out):
                break  # 交回的是已经在途的任务：没有新活了
            return _audit_gate(ctx, r) or dict(r, status=summary(ctx))
        if r.get("reason") != "waiting" or not out:
            return dict(r, status=summary(ctx))
        idle = r  # 没有可派的活，手里还有没交回的任务
        break
    else:
        return dict(halt("stuck", action="连续一百次内部动作后仍在变，检查事件日志"), status=summary(ctx))
    out = _issued(ctx)
    if not out:
        return dict(idle or halt("waiting", action="暂无可派任务，稍后重跑 next"), status=summary(ctx))
    return _hand_back(ctx, out[0], idle)


def _issued(ctx) -> list:
    """在途的任务，按发出的先后。"""
    return ctx.reg.all("SELECT task_id, kind, ref, spec, attempts FROM tasks WHERE status='issued' ORDER BY rowid")


def _hand_back(ctx, row, idle=None) -> dict:
    """把在途的任务原样交回，标上 reissued：它不是新活，不要重复派发。重跑 next 不会攒出一串同样的任务。"""
    spec = jload(row["spec"])
    spec["attempts"], spec["status"], spec["reissued"] = row["attempts"], summary(ctx), True
    if idle:
        spec["idle"] = {"action": idle.get("action"), "pending": idle.get("pending", [])}
    return _audit_gate(ctx, spec) or spec


def submit(ctx, task_id) -> dict:
    ctx.require_contract()
    reg = ctx.reg
    task = reg.one("SELECT * FROM tasks WHERE task_id=?", task_id)
    if not task:
        raise FlowError(["没有这个任务：" + str(task_id)])
    if task["status"] != "issued":
        raise FlowError(["任务 %s 已经处理过，状态是 %s" % (task_id, task["status"])])
    spec = jload(task["spec"])
    try:
        data = steps.load_output(ctx, spec)
        result = steps.STEPS[task["kind"]](ctx, spec, data)
        errors = []
    except (steps.SubmitError, IllegalTransition, FlowError) as ex:
        result, errors = {}, list(getattr(ex, "violations", []) or [str(ex)])
    except Exception as ex:  # 兜底：任何异常都不能让状态往前走
        result, errors = {}, ["引擎异常：" + repr(ex)]
        reg.log("engine", "submit_exception", task_id, {"error": repr(ex)})
    attempts = int(task["attempts"]) + 1
    if errors:
        status = "exhausted" if attempts >= MAX_ATTEMPTS else "issued"
        reg.run("UPDATE tasks SET attempts=?, status=?, result=? WHERE task_id=?", attempts, status, jdump({"ok": False, "violations": errors}), task_id)
        reg.log("engine", "submit_rejected", task_id, {"violations": errors, "attempts": attempts})
        return {"ok": False, "task_id": task_id, "violations": errors, "attempts": attempts, "status": status,
                "next": summary(ctx)}
    reg.run("UPDATE tasks SET attempts=?, status='done', result=?, done_at=? WHERE task_id=?", attempts, jdump(result), util.now(), task_id)
    reg.log("engine", "submit_accepted", task_id, {"kind": task["kind"]})
    return {"ok": True, "task_id": task_id, "result": result, "next": summary(ctx)}
