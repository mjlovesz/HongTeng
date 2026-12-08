"""编排器：next 给出下一步的 TaskSpec 或停点；submit 收回执、校验、跳转状态。

控制流都在这里。所有命令幂等，任何一步停机后重跑同一条命令就接着走。
编排器不调模型、不启动 agent：主会话跑命令，拿到 TaskSpec，派子代理，交回执。
能派的活并行派：连着跑 next，每次给一个还没派过的任务，直到没有新活，才把在途任务里最早的一个交回
（带 reissued: true）。同时在机器上跑的试次数只受卡槽数限制；在途试次的总数受 strategy.max_active_trials 限制，
没写就按卡槽数算。同一个 task_id 不要重复派发。

一轮内环：SE 整体分析（analyze）和各生成器的提案（propose，带实验卡，一个方向最多 2 个）同时发 →
Reviewer 审方案逻辑（review_card：通过、微调、拒绝）→ SE 排顺序（order）→ FO 开发（implement）→
FO 部署启动（deploy）→ Executor 测量（execute）→ FO 写总结和经验（summarize）→ SE 评估、定采纳（verdict）。
在途的试次由 Reviewer 每 30 分钟跟踪一次（track），可以续时或叫停。FO 的续做写在 summarize 的 follow_up 里。
每个生成器都交过提案、在途的试次和任务都清零，进下一轮。
"""
import json
from pathlib import Path

from engine import common
from engine import contract as contract_mod
from engine import dialog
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
TRACK_INTERVAL = 30.0  # 分钟：在途试次这么久跟踪一次
EXPIRY_MARGIN = 10.0  # 分钟：租约还剩这么点时间时，必须由 Reviewer 决定续时还是停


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
    tracked = [track_due_in(ctx, t) for t in reg.all(
        "SELECT * FROM trials WHERE kind='normal' AND status IN ('prepared','leased','deployed')")]
    return {"phase": reg.meta_get("phase"), "inner_stop": reg.meta_get("inner_stop"),
            "stop_requested": reg.meta_get("stop_requested"), "budget": scheduler.budget_state(ctx),
            "work_point": reg.meta_get("work_point"), "sla_missed": reg.meta_get("sla_missed"),
            "trials": counts, "champion": champ,
            "adopted": [r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")],
            "tasks_issued": reg.one("SELECT COUNT(*) AS n FROM tasks WHERE status='issued'")["n"],
            "tasks_exhausted": reg.one("SELECT COUNT(*) AS n FROM tasks WHERE status='exhausted'")["n"],
            "in_flight": [dict(r) for r in reg.all(
                "SELECT task_id, kind, ref, attempts FROM tasks WHERE status='issued' ORDER BY rowid")],
            "no_gain": reg.meta_get("no_gain", 0), "empty_rounds": reg.meta_get("empty_rounds", 0),
            "round": reg.meta_get("round"), "round_analyzed": reg.meta_get("round_analyzed"),
            "se_analysis": se_analysis_path(ctx),
            "proposed": reg.meta_get("proposed_rounds") or {},
            # 离最近的一次进展跟踪还有多少分钟；没有要跟踪的试次是 None。主会话按它定计时器
            "track_due_in": min([d for d in tracked if d is not None], default=None),
            "dialog": dialog.status(ctx)}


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
        if any(old.get(k) != obj.get(k)
               for k in ("workload", "goal", "metrics", "gates", "adapter", "baseline")):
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
    proposals.record_skill_use(ctx, proposals.current_seq(ctx))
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
    reg.meta_set("round", 1)  # 内环按轮走：第 1 轮从 SE 整体分析和各生成器的第一份提案开始
    reg.meta_set("round_analyzed", 0)
    reg.meta_set("proposed_rounds", {})
    reg.log("engine", "champion_set", t["trial_id"], {"version": (prev["version"] + 1) if (prev and pending) else 0})
    reg.log("engine", "round_started", None, {"round": 1})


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
    t = reg.one("SELECT t.trial_id FROM trials t JOIN verdicts v ON v.trial_id=t.trial_id WHERE t.status='summarized'"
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
            # 先给 SE 排在前面的；SE 没排过的排在后面，其中引擎排序分高的先拿卡
            pend.sort(key=lambda r: (r["priority"] is None, r["priority"] or 0, -common.rank(ctx, r)))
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


# 停内环时作废的任务：还没上机的准备工作。已在机器上跑的部署、执行任务，和已评分试次的总结、裁定不作废，
# 跑完交回即归档，卡照常释放。
CANCELLED_ON_STOP = ("propose", "plan_card", "review_card", "implement", "order", "analyze")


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


def _slot_info(slot) -> dict:
    return {k: slot.get(k) for k in ("slot_id", "cards", "container", "ports", "numa", "cpus", "workdir")}


def _trial_paths(ctx, tid) -> dict:
    return {"card": "trials/%s/card.yaml" % tid, "implement": "trials/%s/implement.yaml" % tid,
            "deploy": "trials/%s/deploy.yaml" % tid, "run_dir": "trials/%s/run" % tid, "prof_dir": "trials/%s/prof" % tid}


def se_analysis_path(ctx):
    """最近一份交回的 SE 整体分析。没交过返回 None。"""
    rnd = ctx.reg.meta_get("round_analyzed") or 0
    return "reports/SE整体分析_r%d.md" % rnd if rnd else None


def execute_spec(ctx, trial, lease) -> dict:
    """基线的上机任务书。Executor 从启动服务到清场全包。"""
    c, reg = ctx.contract, ctx.reg
    slot = next(s for s in c["slots"] if s["slot_id"] == lease["slot_id"])
    tid = trial["trial_id"]
    reps = int(c["workload"]["repeats_formal"])
    acc = c.get("accuracy") or {}
    base = c.get("baseline") or {}
    ctx_info = {
        "trial_id": tid, "baseline": True, "title": trial["title"], "slot": _slot_info(slot),
        "baseline_launch": base.get("launch"), "baseline_env": base.get("env"),
        "approved_minutes": lease["approved_minutes"], "workload": dict(c["workload"], work_point=None),
        "numerics_changed": False, "accuracy": acc or None, "small_set": acc.get("small_set") if acc else None,
        "mid_set": acc.get("mid_set") if acc else None, "full_set": acc.get("full_set") if acc else None,
        "vault_budget": c.get("vault_budget", {}), "dialog_room": "baseline",
    }
    todo = [
        "1. 只读核对卡位、容器、占用进程。卡被别人占着就停下报告；契约 authorized 没写的清场动作不要做",
        "2. 核对加载的代码版本、权重和插件，记下校验值",
        "3. 建日志目录，%s，预热 %s 个请求%s" % (
            "按契约 baseline 的启动参数 launch 和环境变量 env 起服务" if base
            else "按需求确认单里的基线启动命令起服务",
            c["workload"]["warmup_requests"],
            "。服务进程和压测发包进程都绑到卡槽的 cpus 上" if slot.get("cpus") else ""),
        "4. 跑约定用例（正确性）。不跑完不进正式测量",
        "5. 每个并发点 %s 各测 %s 轮正式轮，条件 kind 写 formal" % (c["workload"]["concurrency_points"], reps),
    ]
    if acc.get("small_set"):
        todo.append("6. 跑小集 %s，原始输出放进试次目录" % acc["small_set"]["name"])
    if ctx_info["mid_set"]:
        todo.append("7. 跑密封中集：python -I engine/cli.py vault-eval --payload %s --endpoint <服务地址> --trial %s，"
                    "把返回的 query_id 写进 accuracy.mid_query" % (ctx_info["mid_set"], tid))
    if ctx_info["full_set"]:
        todo.append("8. 跑密封全量集：同上，--payload %s，query_id 写进 accuracy.full_query" % ctx_info["full_set"])
    todo += ["采 device 和 host 两种 prof：单独一轮，条件 kind 写 prof，轮次标 profiling: true", "清场：停服务、释放卡",
             "写运行记录 %s" % ("trials/%s/run/run.yaml" % tid)]
    return make_task(
        ctx, "execute", tid, "Executor", "按口径采基线", todo, {},
        {"path": "trials/%s/run/run.yaml" % tid, "format": "yaml"},
        _raw_rules(ctx, trial, lease["approved_minutes"]) + [
            "运行记录字段：start、end（带时区）、slot_id、container、weights_sha256、plugin_sha256、steps（name、ok）、conditions"
            "（condition、kind、rounds：每轮 file、sha256、excluded、reason、profiling）、accuracy",
            "权重或插件的校验值必须和上机前登记的一致；不一致就停下报告，不要换",
            "实际用的启动参数和环境变量记进 trials/%s/cmd/env_snapshot.txt" % tid],
        ctx_info)


def deploy_spec(ctx, trial, lease) -> dict:
    """FO 的部署任务书：在租来的卡槽上把自己的实验部署好、启动服务。测量交给 Executor。"""
    c = ctx.contract
    slot = next(s for s in c["slots"] if s["slot_id"] == lease["slot_id"])
    tid = trial["trial_id"]
    return make_task(
        ctx, "deploy", tid, "FO（%s）" % trial["generator"], "在租来的卡槽上部署并启动本试次的服务",
        ["1. 只读核对卡位、容器、占用进程。卡被别人占着就停下报告；契约 authorized 没写的清场动作不要做",
         "2. 核对实际加载的提交、.so 路径，算出权重和插件的 sha256，要和实现记录一致。不一致就停下报告，不要换",
         "3. 按卡部署本试次的代码和配置，启动脚本放 trials/%s/cmd/。环境变量基线保持不变，只改实验卡写的变量%s"
         % (tid, "。服务进程绑到卡槽的 cpus 上" if slot.get("cpus") else ""),
         "4. 启动服务，等就绪。最多发 5 个请求确认服务活着。正式测量交 Executor，自己不压测",
         "5. 交部署记录：服务地址、提交号、权重和插件的校验值。起不来就如实写 ok: false 和原因"],
        _trial_paths(ctx, tid), {"path": "trials/%s/deploy.yaml" % tid, "format": "yaml"},
        ["机时上限 %s 分钟，从租约发出算起，含 Executor 测量的时间。机时从租约发出记到清场" % lease["approved_minutes"],
         "只动这个卡槽和 trials/%s/。别的试次可能同时在别的卡槽上跑，互不碰" % tid,
         "不改口径、不改负载。实验卡冻结后不改。Reviewer 的微调建议经对话房间下达，步骤边界看一眼",
         "部署记录字段：ok（失败才写 false）、endpoint、code_commit、weights_sha256、plugin_sha256；"
         "失败时另写 errors（列表）和 minutes（可省，省了按租约发出到现在算）"],
        dict(_trial_paths(ctx, tid), trial_id=tid, title=trial["title"], generator=trial["generator"],
             slot=_slot_info(slot), approved_minutes=lease["approved_minutes"], dialog_room=tid,
             se_analysis=se_analysis_path(ctx)))


def measure_spec(ctx, trial, lease) -> dict:
    """试次的测量任务书。Executor 只测量和记录：服务是 FO 部署的，占卡时间从 FO 部署开始算。"""
    c, reg = ctx.contract, ctx.reg
    slot = next(s for s in c["slots"] if s["slot_id"] == lease["slot_id"])
    tid = trial["trial_id"]
    reps = int(c["workload"]["repeats_formal"])
    acc = c.get("accuracy") or {}
    numerics = bool(trial["numerics_changed"])
    dep = jload(trial["deploy"]) or {}
    ctx_info = dict(_trial_paths(ctx, tid), trial_id=tid, baseline=False, title=trial["title"], generator=trial["generator"],
                    slot=_slot_info(slot), approved_minutes=lease["approved_minutes"],
                    workload=dict(c["workload"], work_point=reg.meta_get("work_point")),
                    occupancy_start=lease["granted_at"], endpoint=dep.get("endpoint"),
                    numerics_changed=numerics, accuracy=acc or None,
                    small_set=acc.get("small_set") if numerics else None, mid_set=acc.get("mid_set") if numerics else None,
                    full_set=None, vault_budget=c.get("vault_budget", {}), dialog_room=tid)
    todo = [
        "1. 只读核对卡位、容器、占用进程，确认 FO 部署的服务还在（任务书 context.endpoint 可达）",
        "2. 核对实际加载的提交、.so 路径、权重和插件的 sha256，要和部署记录、实现记录一致。不一致就停下报告，不要换",
        "3. 预热 %s 个请求。服务已在跑，不重启%s" % (
            c["workload"]["warmup_requests"], "；压测发包进程绑到卡槽的 cpus 上" if slot.get("cpus") else ""),
        "4. 跑约定用例（正确性）。不跑完不进正式测量",
        "5. 工作点（%s）和并发 1 各测 %s 轮正式轮（kind 分别写 work_point、c1）；其余并发点短轮 2 轮（kind 写 sweep）"
        % (reg.meta_get("work_point"), reps),
    ]
    if ctx_info["small_set"]:
        todo.append("6. 跑小集 %s，原始输出放进试次目录" % acc["small_set"]["name"])
    if ctx_info["mid_set"]:
        todo.append("7. 跑密封中集：python -I engine/cli.py vault-eval --payload %s --endpoint <服务地址> --trial %s，"
                    "把返回的 query_id 写进 accuracy.mid_query" % (ctx_info["mid_set"], tid))
    todo += ["采 prof（实验卡写了要采才采）：单独一轮，条件 kind 写 prof，轮次标 profiling: true",
             "清场：停服务、释放卡", "写运行记录 %s" % ("trials/%s/run/run.yaml" % tid)]
    return make_task(
        ctx, "execute", tid, "Executor", "测量 FO 部署好的服务，写事实记录", todo,
        {"card": ctx_info["card"], "implement": ctx_info["implement"], "deploy": ctx_info["deploy"]},
        {"path": "trials/%s/run/run.yaml" % tid, "format": "yaml"},
        _raw_rules(ctx, trial, lease["approved_minutes"]) + [
            "运行记录字段：start、end（带时区）、slot_id、container、weights_sha256、plugin_sha256、steps（name、ok）、conditions"
            "（condition、kind、rounds：每轮 file、sha256、excluded、reason、profiling）、accuracy",
            "steps 的顺序固定：check_env → warmup → correctness → small_set（改数值时）→ formal → sweep → prof（可选）→ cleanup",
            "start 照抄任务书 context.occupancy_start：占卡时间从租约发出算起，FO 部署的时间也在里面。end 写清场结束的时间",
            "只动这个卡槽和 trials/%s/。不改 FO 的代码、配置和实验卡。只报事实，不判收益" % tid,
            "权重或插件的校验值必须和上机前登记的一致；不一致就停下报告，不要换"],
        ctx_info)


def result_context(ctx, trial) -> dict:
    """一个跑完的试次：评分、门禁、预期、机器判定。FO 写总结和 SE 裁定都读这一份。"""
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
        row = exp.get(ctx, eid)
        if row:
            cited.append({"experience_id": eid, "statement": row["statement"]})
    out = {"trial_id": tid, "title": trial["title"], "generator": trial["generator"], "card": "trials/%s/card.yaml" % tid,
           "card_sha256": trial["card_sha256"], "run_id": run["run_id"] if run else None,
           "gates": [dict(r) for r in reg.all("SELECT gate, ok, detail FROM gate_results WHERE trial_id=? AND run_id=?", tid,
                                              run["run_id"] if run else "")],
           "scores": scores, "baseline": base, "expected": card.get("expected"), "primary": c["goal"]["primary"],
           "sla": c["goal"]["sla"], "machine_eligible": bool(el and el["eligible"]),
           "machine_reasons": jload(el["reasons"]) if el else [], "acceptance": jload(el["acceptance"]) if el else [],
           "cited_experiences": cited, "prof_dir": "trials/%s/prof" % tid, "deploy": jload(trial["deploy"]),
           "tracks": [dict(r) for r in reg.all("SELECT seq, decision, extend_minutes, comments, reviewer, at FROM tracks"
                                               " WHERE trial_id=? ORDER BY seq", tid)],
           "dialog_room": tid, "se_analysis": se_analysis_path(ctx)}
    summ = reg.one("SELECT * FROM summaries WHERE trial_id=?", tid)
    if summ:
        out["summary"] = {"path": "trials/%s/summary.yaml" % tid, "outcome": summ["outcome"],
                          "met_target": bool(summ["met_target"]), "continue": bool(summ["continue_flag"]),
                          "narrative": summ["narrative"], "analysis": summ["analysis"],
                          "evidence": jload(summ["evidence"]), "experiences": jload(summ["experiences"]) or [],
                          "follow_up": jload(summ["follow_up"]), "authored_by": summ["authored_by"]}
    return out


def stopped_trials(ctx) -> list:
    """关掉或否决的试次和它们的原因。后面的提案、SE 分析和排序都要读，不重走已经关掉的路。"""
    out = []
    for t in ctx.reg.all("SELECT trial_id, generator, title, status, close_reason, parent_trial FROM trials WHERE kind='normal'"
                         " AND status IN ('rejected','closed') ORDER BY rowid DESC LIMIT 30"):
        out.append({"trial_id": t["trial_id"], "generator": t["generator"], "title": t["title"], "status": t["status"],
                    "why": jload(t["close_reason"]) or [], "parent_trial": t["parent_trial"]})
    return out


def propose_context(ctx, generator) -> dict:
    reg, c = ctx.reg, ctx.contract
    primary = c["goal"]["primary"]
    recent = []
    for t in reg.all("SELECT * FROM trials WHERE kind='normal' AND generator!='audit' AND status IN"
                     " ('archived','closed','rejected','scored','summarized') ORDER BY rowid DESC LIMIT 8"):
        cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", t["candidate_id"])
        card = jload(t["card"]) or {}
        v = reg.one("SELECT attribution, adopt, narrative FROM verdicts WHERE trial_id=?", t["trial_id"])
        sc = reg.one("SELECT median, gain, calib, in_expected FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?",
                     t["trial_id"], primary)
        gates = [r["gate"] for r in reg.all("SELECT DISTINCT gate FROM gate_results WHERE trial_id=? AND ok=0", t["trial_id"])]
        recent.append({"trial_id": t["trial_id"], "title": t["title"], "status": t["status"],
                       "attribution": v["attribution"] if v else None, "adopt": bool(v["adopt"]) if v else False,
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
    return {"generator": generator, "primary": primary, "round": reg.meta_get("round") or 1,
            "max_proposals_per_round": steps.MAX_PROPOSALS_PER_ROUND,
            "metrics": {m: {"direction": s["direction"]} for m, s in c["metrics"].items()},
            "baseline": base, "targets": c["goal"].get("targets", {}), "sla": c["goal"]["sla"],
            "sla_missed": reg.meta_get("sla_missed"), "boundary": c["boundary"], "workload": c["workload"],
            "remaining_minutes": scheduler.budget_state(ctx)["remaining_minutes"],
            "recent_trials": recent, "already_taken": taken, "rejected_candidates": rejected,
            "stopped_trials": stopped_trials(ctx),
            "falsified": [dict(r) for r in reg.all("SELECT assumption_key, evidence_trial, note FROM falsified")],
            "experiences": experiences,
            "se_analysis": se_analysis_path(ctx), "prof_dir": "trials/%s/prof" % (common.baseline_trial(ctx) or ""),
            "adopted": [{"trial_id": r["trial_id"], "title": (reg.one("SELECT title FROM trials WHERE trial_id=?", r["trial_id"]) or {})["title"]}
                        for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")]}


def analyze_context(ctx, rnd) -> dict:
    """SE 整体分析要读的：基线分数、目标差距、每个试次的结果和停止原因、采纳项、全部有效经验。"""
    reg, c = ctx.reg, ctx.contract
    ch = common.champion_row(ctx)
    base_tid = ch["baseline_trial"] if ch else None
    scores = [dict(r) for r in reg.all("SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND scope='work_point'",
                                       base_tid or "")]
    trials = []
    for t in reg.all("SELECT * FROM trials WHERE kind='normal' ORDER BY rowid"):
        item = {"trial_id": t["trial_id"], "generator": t["generator"], "title": t["title"], "status": t["status"],
                "round": t["round"], "parent_trial": t["parent_trial"], "why": jload(t["close_reason"]) or []}
        summ = reg.one("SELECT outcome, met_target, narrative FROM summaries WHERE trial_id=?", t["trial_id"])
        if summ:
            item.update(outcome=summ["outcome"], met_target=bool(summ["met_target"]), summary=summ["narrative"])
        v = reg.one("SELECT attribution, adopt, narrative FROM verdicts WHERE trial_id=?", t["trial_id"])
        if v:
            item.update(attribution=v["attribution"], adopt=bool(v["adopt"]), verdict=v["narrative"])
        sc = reg.one("SELECT median, gain, in_expected FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?",
                     t["trial_id"], c["goal"]["primary"])
        if sc:
            item.update(actual_median=sc["median"], gain=sc["gain"], in_expected=bool(sc["in_expected"]))
        card = jload(t["card"]) or {}
        if (card.get("expected") or {}).get(c["goal"]["primary"]):
            item["expected"] = card["expected"][c["goal"]["primary"]]
        item["tracks"] = [dict(r) for r in reg.all("SELECT seq, decision, comments, at FROM tracks WHERE trial_id=? ORDER BY seq",
                                                   t["trial_id"])]
        trials.append(item)
    return {"round": rnd, "primary": c["goal"]["primary"], "metrics": list(c["metrics"]),
            "targets": c["goal"].get("targets", {}), "sla": c["goal"]["sla"], "sla_missed": reg.meta_get("sla_missed"),
            "baseline_trial": base_tid, "work_point": reg.meta_get("work_point"), "baseline_scores": scores,
            "trials": trials,
            "adopted": [{"trial_id": r["trial_id"], "title": (reg.one("SELECT title FROM trials WHERE trial_id=?", r["trial_id"]) or {})["title"]}
                        for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")],
            "experiences": [{"experience_id": e.get("experience_id"), "kind": e.get("kind"), "statement": e.get("statement"),
                             "source": e.get("source"), "scope": e.get("scope")} for e in exp.load_entries(ctx, status="valid")],
            "prof_dir": "trials/%s/prof" % (base_tid or ""), "hostprof_dir": "trials/%s/hostprof" % (base_tid or ""),
            "previous": se_analysis_path(ctx), "reports_dir": "reports",
            "active_rooms": [t["trial_id"] for t in reg.all(
                "SELECT trial_id FROM trials WHERE status IN ('prepared','leased','deployed') AND kind='normal'")]}


def card_doc(c) -> dict:
    return {"required": ["theory（what、why_faster、question、hypothesis 四项）", "expected（主指标要有 range、upper、basis）",
                         "mechanism_holds_if、mechanism_fails_if",
                         "trial_plan（列表）", "changes（types 与候选一致，files 是白名单）",
                         "numerics_changed", "resources（cards、npu_minutes、hostprof）", "acceptance", "compare_to", "cited_experiences"],
            "acceptance_ops": {"lt/le/gt/ge": "value", "between": "range: [下限, 上限]",
                               "within_pct": "value（相对基线的百分比）"},
            "metrics": list(c["metrics"])}


# ---------------- 选下一步 ----------------

def _task_out(ctx, kind, ref) -> bool:
    """这一步的任务已经发出、还没交回。"""
    return bool(ctx.reg.one("SELECT 1 FROM tasks WHERE status='issued' AND kind=? AND ref IS ?", kind, ref))


def _awaiting_order(ctx) -> list:
    """过了评审、SE 还没排先后的试次。"""
    return [t for t in ctx.reg.all("SELECT * FROM trials WHERE status='planned' AND priority IS NULL ORDER BY rowid")
            if (jload(t["review"]) or {}).get("approved")]


def track_due_in(ctx, t, now=None):
    """离这个试次的下一次进展跟踪还有多少分钟。不在跟踪范围内的返回 None。

    试次的准备、部署、测量任务在途满 30 分钟跟踪一次；在机器上的，租约快到期（剩 10 分钟）时必须由 Reviewer
    决定续时还是停，所以取两者里更早的。
    """
    reg = ctx.reg
    if t["status"] not in state.TRACKED_TRIAL_STATUSES:
        return None
    now = now or util.now()
    task = reg.one("SELECT issued_at FROM tasks WHERE status='issued' AND ref=? AND kind IN ('implement','deploy','execute')"
                   " ORDER BY rowid LIMIT 1", t["trial_id"])
    if not task:
        return None  # 等卡、等机时的试次没有在途的任务，不跟踪
    try:
        due = TRACK_INTERVAL - util.minutes_between(t["tracked_at"] or task["issued_at"], now)
    except (TypeError, ValueError):
        due = 0.0
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", t["trial_id"])
    if lease and t["status"] in ("leased", "deployed"):
        try:
            due = min(due, float(lease["approved_minutes"]) - util.minutes_between(lease["granted_at"], now) - EXPIRY_MARGIN)
        except (TypeError, ValueError):
            due = 0.0
    return due


def _track_due(ctx) -> list:
    now = util.now()
    out = []
    for t in ctx.reg.all("SELECT * FROM trials WHERE kind='normal' AND status IN ('prepared','leased','deployed') ORDER BY rowid"):
        due = track_due_in(ctx, t, now)
        if due is not None and due <= 0 and not _task_out(ctx, "track", t["trial_id"]):
            out.append(t["trial_id"])  # 返回 None 的是等卡、没有在途任务的试次，不跟踪
    return out


def track_spec(ctx, t) -> dict:
    reg = ctx.reg
    tid = t["trial_id"]
    seq = int(t["track_count"] or 0) + 1
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid)
    return make_task(
        ctx, "track", tid, "Reviewer", "跟踪进展：实验有没有跑偏，机时够不够",
        ["读实验卡、实现记录、部署记录（有的话）、运行目录里的事实，以及对话房间里已有的往来",
         "经对话房间向 FO 了解进展：做到哪一步、在做什么方向、有没有动实验卡上没写的东西。"
         "有提问就等人答（主会话会派 FO 对话分身进房间）",
         "对照实验卡判断：在轨、跑偏、做不完。跑偏的把微调建议用 suggestion 发进房间，交给在跑的 FO，并写进 comments",
         "租约快到期的，判断停下还是续时：实验快做完且有希望成功的才续，分钟数写 extend_minutes",
         "把结论写到输出路径"],
        {"card": "trials/%s/card.yaml" % tid, "implement": "trials/%s/implement.yaml" % tid,
         "deploy": "trials/%s/deploy.yaml" % tid, "run_dir": "trials/%s/run" % tid},
        {"path": "trials/%s/track-%d.yaml" % (tid, seq), "format": "yaml"},
        ["decision 只能是 continue、adjust、stop",
         "判 stop 之前确认：做的和实验卡不是一回事，或明显做不完，或继续只是浪费机时",
         "extend_minutes 只在契约剩余的总机时里续，不够会被拒；要追加总机时得由人批",
         "不改实验卡、不改运行记录、不改口径"],
        {"trial_id": tid, "title": t["title"], "generator": t["generator"], "seq": seq, "status": t["status"],
         "card": "trials/%s/card.yaml" % tid, "card_sha256": t["card_sha256"],
         "implement": "trials/%s/implement.yaml" % tid, "deploy": jload(t["deploy"]),
         "lease": {k: lease[k] for k in ("lease_id", "slot_id", "granted_at", "approved_minutes")} if lease else None,
         "now": util.now(), "dialog_room": tid, "se_analysis": se_analysis_path(ctx)})


def analyze_spec(ctx, rnd) -> dict:
    c = ctx.contract
    path = "reports/SE整体分析_r%d.md" % rnd
    return make_task(
        ctx, "analyze", "r%d" % rnd, "Strategist",
        "第 %d 轮：自顶向下分析时间花在哪、资源用得怎样，定整体优化方向" % rnd,
        ["从顶往下拆：端到端 → 阶段（prefill、decode、调度、通信、host）→ 算子。每一层给占比和证据",
         "资源利用率：AI Core、Vector、HBM 带宽各用了多少；通算有没有重叠；设备空泡（Free）占多少",
         "有 prof 就看 prof：用 msagent-profiler-breakdown 等工具拆 DB，看算子达成率、空泡、通算重叠",
         "对照目标：离 SLA 和 target 还差多少，差距落在哪一段",
         "读全部经验（项目库和共享库）和已关闭试次的原因，不重走证伪过的路",
         "给出整体优化方向和各方向的机会点，各 FO 提案时要引用",
         "报告第一屏是结论表：各段耗时占比和主要瓶颈"],
        {"reports_dir": "reports"},
        {"path": path, "format": "md"},
        ["每个数字标证据等级：【实测】【源码】【推算】【未定论】",
         "结论要有证据。缺数据的写清缺什么、怎么采",
         "写完要下发：用 dialog_post（kind: se_report）把报告路径发进每个在跑试次的对话房间"],
        analyze_context(ctx, rnd))


def order_spec(ctx, waiting) -> dict:
    reg, c = ctx.reg, ctx.contract
    primary = c["goal"]["primary"]
    tid = reg.next_id("k")
    items = []
    for t in waiting:
        card = jload(t["card"]) or {}
        cand = reg.one("SELECT confidence, cost_tier, budget_npu_minutes FROM candidates WHERE candidate_id=?", t["candidate_id"])
        items.append({"trial_id": t["trial_id"], "title": t["title"], "generator": t["generator"],
                      "expected": (card.get("expected") or {}).get(primary), "confidence": cand["confidence"] if cand else None,
                      "cost_tier": cand["cost_tier"] if cand else None,
                      "budget_npu_minutes": cand["budget_npu_minutes"] if cand else None,
                      "review": (jload(t["review"]) or {}).get("comments"), "parent_trial": t["parent_trial"]})
    return make_task(
        ctx, "order", None, "Strategist", "给过了评审的实验排先后",
        ["读每个试次的实验卡、Reviewer 的意见、SE 整体分析（有的话）",
         "收益大、代价小、把握大的排前面。互为前提的按前提先后来",
         "输出试次编号列表，先做的在前，写清依据"],
        {"trials": items, "se_analysis": se_analysis_path(ctx)},
        {"path": "tasks/out/order-%s.yaml" % tid, "format": "yaml"},
        ["order 要正好列出任务书里的全部试次，不重复",
         "排序只看技术上的先后和收益、代价，不写“等卡”。有卡的都会并行做"],
        {"trial_ids": [t["trial_id"] for t in waiting], "trials": items}, task_id=tid)


def summarize_spec(ctx, t) -> dict:
    tid = t["trial_id"]
    return make_task(
        ctx, "summarize", tid, "FO（%s）" % t["generator"], "对照预期分析结果，写实验总结和经验",
        ["读实验卡、评分、门禁结果、运行记录、部署记录和 prof",
         "先判定结果属于哪一类：as_expected 符合预期；partial 有提升但没到预期；no_effect 没效果或更差",
         "分析原因，这一步最重要：先查改动有没有按设计完全生效（实践问题：身份核对记录、日志、开关），"
         "再查推导（理论问题）。需要 prof 而这次没采的，写进续做提案",
         "每一类结果都要总结经验，写经验条目",
         "met_target 照数据写：主指标落在预期区间内、验收标准全过就是 true。引擎会核对",
         "达到自己提的目标，这条实验线就停。没达到、还有修复或优化思路的，写续做提案 follow_up"
         "（candidate 加 card），它会重新过评审和排序"],
        {"card": "trials/%s/card.yaml" % tid, "run_dir": "trials/%s/run" % tid, "deploy": "trials/%s/deploy.yaml" % tid},
        {"path": "trials/%s/summary.yaml" % tid, "format": "yaml"},
        ["总结的第一句讲清做了什么实验、提升了多少。没达标的说明差多少",
         "分析只写有证据的。没验证的写进阻塞或未验证项",
         "经验条目字段：kind（pitfall / practice / corrected / checkpoint）、statement、evidence；trigger 和 scope 可省略",
         "不改实验卡、不改运行记录、不改口径"],
        result_context(ctx, t))


def verdict_spec(ctx, t) -> dict:
    tid = t["trial_id"]
    return make_task(
        ctx, "verdict", tid, "Strategist", "评估 FO 的实验总结，定归因和采纳",
        ["读 FO 的实验总结、实验卡、评分、门禁结果和证据",
         "评总结合不合理：归因有没有证据，经验条目成不成立",
         "写你自己的归因：一致 / 实践问题 / 理论问题 / 未归因，给出证据",
         "是否采纳：只能否决机器判定通过的试次，不能放宽",
         "FO 的每条经验条目逐条判收不收",
         "把裁定写到输出路径"],
        {"summary": "trials/%s/summary.yaml" % tid, "card": "trials/%s/card.yaml" % tid,
         "run_dir": "trials/%s/run" % tid},
        {"path": "trials/%s/verdict.yaml" % tid, "format": "yaml"},
        ["机器判定只能被收窄：machine_eligible 为 false 时 adopt 必须是 false",
         "归因为未归因的试次不能采纳",
         "实际落在预期区间外、又要采纳时，要有被认可的经验条目",
         "experience_verdicts 要覆盖 FO 总结里的每一条经验",
         "summary_ok 写 FO 的总结是否合理"],
        result_context(ctx, t))


def choose(ctx):
    """挑一件现在就能做、而且还没派出去的活。同一步的任务在途，就去看下一件，不等它。
    先后顺序是先把最早的试次往前推，它的一步在途，再看下一个试次。所以连着跑 next，能派的活一个一个都会派出去。"""
    reg, phase = ctx.reg, ctx.reg.meta_get("phase")
    ex = reg.one("SELECT task_id FROM tasks WHERE status='exhausted' ORDER BY rowid LIMIT 1")
    if ex:
        return halt("task_exhausted", task_id=ex["task_id"], action="人看过错误后跑 redo，或改掉问题再 redo")
    for t in reg.all("SELECT * FROM trials WHERE status='leased' ORDER BY rowid"):
        lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", t["trial_id"])
        if t["kind"] == "baseline":
            if _task_out(ctx, "execute", t["trial_id"]):
                continue
            return execute_spec(ctx, t, lease)
        if _task_out(ctx, "deploy", t["trial_id"]):
            continue
        return deploy_spec(ctx, t, lease)
    for t in reg.all("SELECT * FROM trials WHERE status='deployed' ORDER BY rowid"):
        if _task_out(ctx, "execute", t["trial_id"]):
            continue
        lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", t["trial_id"])
        return measure_spec(ctx, t, lease)
    for t in reg.all("SELECT * FROM trials t WHERE t.status='scored' AND t.kind='normal' AND NOT EXISTS"
                     " (SELECT 1 FROM summaries s WHERE s.trial_id=t.trial_id) ORDER BY t.rowid"):
        if _task_out(ctx, "summarize", t["trial_id"]):
            continue
        return summarize_spec(ctx, t)
    for t in reg.all("SELECT * FROM trials t WHERE t.status='summarized' AND NOT EXISTS"
                     " (SELECT 1 FROM verdicts v WHERE v.trial_id=t.trial_id) ORDER BY t.rowid"):
        if _task_out(ctx, "verdict", t["trial_id"]):
            continue
        return verdict_spec(ctx, t)
    if phase == "setup":
        if reg.one("SELECT 1 FROM trials WHERE kind='baseline' AND status='leased'"):
            return halt("waiting", action="基线在上机，等运行记录交回")  # 立项阶段没有别的活，更不能再建一个基线
        return _choose_setup(ctx)
    if phase == "inner":
        for t in reg.all("SELECT * FROM trials WHERE status='queued' AND kind='normal' ORDER BY rowid"):
            if _task_out(ctx, "plan_card", t["trial_id"]):
                continue
            return plan_card_spec(ctx, t)
        for t in reg.all("SELECT * FROM trials WHERE status='planned' ORDER BY rowid"):
            if (jload(t["review"]) or {}).get("approved"):
                continue
            if _task_out(ctx, "review_card", t["trial_id"]):
                continue
            return review_spec(ctx, t)
        return _choose_inner(ctx)
    if phase == "closing":
        return _choose_closing(ctx)
    if phase == "outer":
        return _choose_distill(ctx)
    if phase == "done":
        return halt("project_complete")
    return halt("unknown_phase", phase=phase)


def plan_card_spec(ctx, t) -> dict:
    """Reviewer 给了微调意见之后，FO 按意见改卡。"""
    reg, c = ctx.reg, ctx.contract
    cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", t["candidate_id"])
    return make_task(ctx, "plan_card", t["trial_id"], "FO（%s）" % t["generator"], "按 Reviewer 的微调意见改实验卡",
                     ["读 Reviewer 的意见和原来的卡", "只改意见指出的地方：预期区间、验收标准、改动范围、试次计划",
                      "compare_to 指向当前对照", "把改好的卡写到原来的路径"],
                     {"review_comments": (jload(t["review"]) or {}).get("comments"), "card": "trials/%s/card.yaml" % t["trial_id"]},
                     {"path": "trials/%s/card.yaml" % t["trial_id"], "format": "yaml"},
                     ["预期要在看到数据之前定死，必须是区间，不能是点估计", "验收标准必须能用数据判定，且含主指标一条",
                      "改动白名单不能超出契约的优化边界，改动类型要和候选一致"],
                     dict(card_doc(c), compare_to=_compare_target(ctx), candidate=jload(cand["body"])))


def review_spec(ctx, t) -> dict:
    """Reviewer 审实验方案的整体逻辑。"""
    return make_task(ctx, "review_card", t["trial_id"], "Reviewer", "审实验方案的整体逻辑",
                     ["读实验卡和候选。看方案讲不讲得通：为什么能变快、预期怎么推出来的、怎么判定成没成、改动范围是不是只做这一件事",
                      "逻辑有不清晰的，经对话房间问 FO（主会话会派 FO 对话分身进房间），问清了再下结论",
                      "三种结论：approve 通过；adjust 微调，把建议用 suggestion 发进房间并写进 comments，FO 会按意见改卡；"
                      "reject 拒绝，这条实验线停掉",
                      "把结论写到输出路径"],
                     {"card": "trials/%s/card.yaml" % t["trial_id"], "dialog_room": t["trial_id"]},
                     {"path": "trials/%s/review.yaml" % t["trial_id"], "format": "yaml"},
                     ["预期必须在上机前定死，验收标准必须能用数据判定",
                      "只审方案逻辑，不逐项对参数。通过也要写依据",
                      "微调的建议要具体到改哪一项、改成什么；拒绝要写清为什么这条路走不通",
                      "实验卡冻结后不能改；要改就走 adjust，由 FO 改"],
                     {"card_sha256": t["card_sha256"], "metrics": list(ctx.contract["metrics"]),
                      "se_analysis": se_analysis_path(ctx), "dialog_room": t["trial_id"],
                      "parent_trial": t["parent_trial"]})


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
    # 过了评审的试次一起交给 SE 排先后
    if not _task_out(ctx, "order", None):
        waiting = _awaiting_order(ctx)
        if waiting:
            return order_spec(ctx, waiting)
    # 到点的进展跟踪交给 Reviewer，一次一个
    for tid in _track_due(ctx):
        return track_spec(ctx, reg.one("SELECT * FROM trials WHERE trial_id=?", tid))
    # 准备不占卡，按 SE 排的顺序发下去，都并行做
    for t in reg.all("SELECT * FROM trials WHERE status='planned' ORDER BY priority, rowid"):
        if t["priority"] is None or not (jload(t["review"]) or {}).get("approved"):
            continue
        if _task_out(ctx, "implement", t["trial_id"]):
            continue
        return make_task(ctx, "implement", t["trial_id"], "FO（%s）" % t["generator"], "本地开发与上机前准备",
                         ["在本地分支开发，只改白名单里的文件", "改了代码要编译通过", "记提交号，未提交的改动存补丁",
                          "记权重和插件的 sha256，部署和测量时核对用",
                          "在进度文件 trials/%s/progress.md 里记进度：做到哪一步、在做什么。Reviewer 跟踪时对话分身要读它"
                          % t["trial_id"]],
                         dict(_trial_paths(ctx, t["trial_id"]), se_analysis=se_analysis_path(ctx)),
                         {"path": "trials/%s/implement.yaml" % t["trial_id"], "format": "yaml"},
                         ["实际改动文件不能超出实验卡的白名单",
                          "字段：branch、commit、changed_files、build_ok、artifacts（weights_sha256、plugin_sha256）、patch_path（可选）",
                          "步骤边界和每次本地计时醒来，用 dialog_read 看一眼对话房间有没有微调建议或结论"],
                         dict(_trial_paths(ctx, t["trial_id"]), dialog_room=t["trial_id"],
                              allowlist=(jload(t["card"]) or {}).get("changes", {}).get("files", [])))
    # 一轮的开头：SE 的整体分析和各生成器的提案同时发，不等彼此
    rnd = reg.meta_get("round") or 1
    if (reg.meta_get("round_analyzed") or 0) < rnd and not _task_out(ctx, "analyze", "r%d" % rnd):
        return analyze_spec(ctx, rnd)
    gens = (c.get("strategy") or {}).get("generators") or ["default"]
    done = reg.meta_get("proposed_rounds") or {}
    cap = max_active(ctx)
    inflight = _inflight(ctx)
    # 连续空提案到了上限：不再提，等在途试次跑完按无候选收口（期间有候选准入的话，计数已经清零）
    spent = reg.meta_get("empty_rounds", 0) >= c["stop"]["empty_rounds"]
    proposing = []
    if inflight < cap and not spent:
        idx = reg.meta_get("generator_index", 0)
        for i in range(len(gens)):  # 轮转的起点不变：先轮到的生成器先提，它的提案任务在途就轮到下一个
            j = (idx + i) % len(gens)
            if _task_out(ctx, "propose", gens[j]):
                proposing.append(gens[j])
                continue
            if done.get(gens[j]) == rnd:
                continue  # 这一轮已经交过提案
            reg.meta_set("generator_index", (j + 1) % len(gens))
            tid = reg.next_id("k")
            return make_task(ctx, "propose", gens[j], "FO（%s）" % gens[j],
                             "第 %d 轮提案：一个方向，最多 %d 个实验，每个带实验卡" % (rnd, steps.MAX_PROPOSALS_PER_ROUND),
                             ["定本轮这一个方向，写成一句话。读基线、SE 整体分析（有的话）、经验和已证伪集",
                              "每个提案写 {candidate: {...}, card: {...}, direction: 本轮方向}："
                              "候选的机制、参数、预期区间和推导；"
                              "卡的理论分析四项、机制成立和不成立各应看到什么、试次计划、资源、验收标准",
                              "对照当前 champion，不叠加没进 champion 的采纳项",
                              "只提契约边界内的改动；提不出就交空列表，不硬凑"],
                             {}, {"path": "tasks/out/propose-%s.yaml" % tid, "format": "yaml"},
                             ["候选文件是列表，每项是 {candidate, card, direction}；提不出合格提案就交空列表",
                              "一轮最多 %d 个提案，direction 必须相同" % steps.MAX_PROPOSALS_PER_ROUND,
                              "mechanism_key 与 params_key 合起来是去重键", "budget_npu_minutes 不能超过剩余预算"],
                             propose_context(ctx, gens[j]), task_id=tid)
    # 这一轮收尾：每个生成都交过提案、SE 分析交了、在途的试次和任务都清零，进下一轮
    if inflight == 0 and not _issued(ctx) and all(done.get(g) == rnd for g in gens) \
            and (reg.meta_get("round_analyzed") or 0) >= rnd:
        reg.meta_set("round", rnd + 1)
        reg.log("engine", "round_started", None, {"round": rnd + 1})
        return None
    pend = reg.all("SELECT * FROM trials WHERE status IN ('prepared','deferred')")
    if pend and len(scheduler.active_leases(reg)) >= len(c["slots"]):
        why = "等卡槽：所有槽都被占着"
    elif pend:
        why = "等机时或可用的卡槽：有试次就绪，但剩余机时不够它申请的上限，或同容器里有槽在采 host prof"
    elif proposing:
        why = "等提案：%s 的提案任务在途" % "、".join(proposing)
    elif spent:
        why = "连续 %d 次提案没有新候选，不再提了；等在途试次跑完就收口" % c["stop"]["empty_rounds"]
    elif inflight >= cap:
        why = "在途试次到了上限（%d），等有试次归档再提新候选" % cap
    else:
        why = "这一轮的提案都交了，在等在途的评审、排序或总结"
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
        for e in exp.load_entries(ctx, status="valid"):
            e = dict(e)
            e.pop("body", None)
            e.pop("path", None)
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
