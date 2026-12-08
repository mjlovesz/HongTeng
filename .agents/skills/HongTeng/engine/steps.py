"""每一步的校验与落地。子代理交回的文件先过这里的检查，全部通过才改状态；任何一条不过就原样退回。

硬规则：机器判定只能被收窄，不能被放宽。日常实验由 SE（Strategist）裁定，收窄的规矩一样。
"""

import json
import re
from pathlib import Path

from engine import common
from engine import contract as contract_mod
from engine import experience as exp
from engine import proposals
from engine import scheduler
from engine import scorer
from engine import state
from engine import util
from engine import yamllite
from engine.registry import jdump, jload

MAX_RETESTS = 2
MAX_REVISIONS = 3
MAX_ADJUSTS = 3
MAX_PROPOSALS_PER_ROUND = 2
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
ATTRIBUTIONS = ("consistent", "practice", "theory", "unattributed")
OUTCOMES = ("as_expected", "partial", "no_effect")
TRACK_DECISIONS = ("continue", "adjust", "stop")


class SubmitError(Exception):
    def __init__(self, violations):
        super().__init__("；".join(violations))
        self.violations = list(violations)


STEPS = {}


def _step(name):
    def deco(fn):
        STEPS[name] = fn
        return fn
    return deco


def load_output(ctx, spec):
    p = ctx.root / spec["output"]["path"]
    if not p.is_file():
        raise SubmitError(["没有找到输出文件：" + spec["output"]["path"]])
    try:
        text = p.read_text(encoding="utf-8")
        if spec["output"].get("format") == "md":
            return {"text": text}  # 报告类产出是 Markdown，原文读进来，不做结构解析
        return json.loads(text) if p.suffix == ".json" else yamllite.loads(text)
    except (ValueError, OSError) as ex:
        raise SubmitError(["输出文件解析不了：" + str(ex)])


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _nonempty(s) -> bool:
    return isinstance(s, str) and bool(s.strip())


def _need(d, keys, name) -> list:
    if not isinstance(d, dict):
        return [name + " 要是映射"]
    return ["%s 缺 %s" % (name, k) for k in keys if k not in d]


def _trial(ctx, ref):
    row = ctx.reg.one("SELECT * FROM trials WHERE trial_id=?", ref)
    if not row:
        raise SubmitError(["没有这个试次：" + str(ref)])
    return row


def _types(changes):
    if not isinstance(changes, dict):
        return None
    t = changes.get("types", changes.get("type"))
    if isinstance(t, str):
        return [t]
    return t if isinstance(t, list) and t else None


def _card_unchanged(ctx, trial) -> bool:
    p = common.card_path(ctx, trial)
    return p.is_file() and util.sha256_file(p) == trial["card_sha256"]


def _experiences_exist(ctx, ids) -> list:
    return ["引用的经验条目不存在：%s" % i for i in (ids or []) if not exp.exists(ctx, i)]


# ---------------- A 立项 ----------------

@_step("survey")
def survey(ctx, spec, data):
    e = _need(data, ["cards_total", "cards_free", "memory_used_gb", "container", "versions", "occupied",
                     "numa", "slots_available"], "环境记录")
    if e:
        raise SubmitError(e)
    ctx.reg.meta_set("survey", data)
    ctx.reg.log("agent", "survey", None, {"container": data["container"], "cards_free": data["cards_free"]})
    return {"recorded": True, "cards_free": data["cards_free"]}


# ---------------- B1 提案 ----------------

def candidate_errors(x, ctx) -> list:
    c = ctx.contract
    e = _need(x, ["generator", "title", "mechanism_key", "params_key", "assumption_keys", "expected", "confidence",
                  "cost_tier", "changes", "numerics_changed", "budget_npu_minutes"], "候选")
    if e:
        return e
    for k in ("title", "mechanism_key", "params_key", "generator"):
        if not _nonempty(x[k]):
            e.append(k + " 要是非空字符串")
    types = _types(x["changes"])
    if not types:
        e.append("changes.types 要列改动类型：" + "、".join(contract_mod.BOUNDARY_TYPES))
    else:
        for t in types:
            if t not in contract_mod.BOUNDARY_TYPES:
                e.append("改动类型不认识：" + str(t))
            elif not c["boundary"][t]:
                e.append("契约的优化边界不允许 " + t)
    if not isinstance(x["assumption_keys"], list):
        e.append("assumption_keys 要是列表，可以写空列表")
    if not _num(x["confidence"]) or not 0 <= x["confidence"] <= 1:
        e.append("confidence 要是 0 到 1 的数")
    if x["cost_tier"] not in scorer.COST:
        e.append("cost_tier 只能是 low、mid、high")
    primary = c["goal"]["primary"]
    expd = x["expected"]
    if not isinstance(expd, dict) or not isinstance(expd.get(primary), dict):
        e.append("expected 要有主指标 %s 的预期" % primary)
    else:
        pe = expd[primary]
        if not common.range_ok(pe.get("range")):
            e.append("主指标的预期 range 要是 [下限, 上限]")
        if not _num(pe.get("upper")):
            e.append("主指标的预期要有上界 upper")
        if not _nonempty(pe.get("basis")):
            e.append("预期要有推导依据 basis")
    if not isinstance(x["numerics_changed"], bool):
        e.append("numerics_changed 要是 true 或 false")
    if x["numerics_changed"] and not (c.get("accuracy") or {}).get("mid_set"):
        e.append("契约没有配中集（accuracy.mid_set），改数值的候选不能进")
    if not _num(x["budget_npu_minutes"]) or x["budget_npu_minutes"] <= 0:
        e.append("budget_npu_minutes 要是正数")
    elif x["budget_npu_minutes"] > scheduler.budget_state(ctx)["remaining_minutes"]:
        e.append("申请的机时超过剩余预算 %.0f 分钟" % scheduler.budget_state(ctx)["remaining_minutes"])
    if types and "code" in types and not x["changes"].get("files"):
        e.append("改代码的候选要列改动文件 changes.files")
    return e


def _write_card(ctx, tid, card) -> str:
    """把提案自带的实验卡落成文件并冻结。内容是子代理交的，引擎只负责原样落盘、记哈希。"""
    p = common.card_path(ctx, {"trial_id": tid})
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    return util.sha256_file(p)


def proposal_shape_ok(item) -> bool:
    """一条提案 = 候选 + 实验卡。续做提案只能写在实验总结的 follow_up 里，不进提案任务。"""
    return (isinstance(item, dict) and isinstance(item.get("candidate"), dict)
            and isinstance(item.get("card"), dict) and not item.get("parent_trial"))


def _admit(ctx, item, batch_at, rnd=None):
    """一条提案的准入检查。候选和实验卡都合格才建候选和试次；不合格也把候选记下来，状态 rejected。
    通过的试次直接进 planned：实验卡在准入这一刻冻结，之后由 Reviewer 审方案逻辑。返回（试次编号或 None，原因清单）。"""
    reg = ctx.reg
    x, card = item["candidate"], item["card"]
    e = ["候选：" + s for s in candidate_errors(x, ctx)]
    e += ["实验卡：" + s for s in card_errors(ctx, card, x.get("changes"), x.get("numerics_changed"))]
    if not e:
        dup = reg.one("SELECT candidate_id FROM candidates WHERE mechanism_key=? AND params_key=? AND status!='rejected'",
                      x["mechanism_key"], x["params_key"])
        if dup:
            e.append("重复：和 %s 的机制与参数相同" % dup["candidate_id"])
        for k in x["assumption_keys"]:
            f = reg.one("SELECT * FROM falsified WHERE assumption_key=?", k)
            if f and not _nonempty(x.get("new_evidence")):
                e.append("假设 %s 已被试次 %s 证伪，没有新证据不许重提" % (k, f["evidence_trial"]))
    cid = reg.next_id("c")
    status = "proposed" if not e else "rejected"
    reg.run("INSERT INTO candidates(candidate_id, generator, title, mechanism_key, params_key, assumption_keys, expected,"
            " confidence, cost_tier, changes, numerics_changed, risk, budget_npu_minutes, evidence, status, body,"
            " reject_reason, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            cid, x.get("generator"), x.get("title"), x.get("mechanism_key"), x.get("params_key"),
            jdump(x.get("assumption_keys")), jdump(x.get("expected")), x.get("confidence"), x.get("cost_tier"),
            jdump(x.get("changes")), int(bool(x.get("numerics_changed"))), jdump(x.get("risk")),
            x.get("budget_npu_minutes"), jdump(x.get("evidence")), status, jdump(x), jdump(e), batch_at)
    if e:
        reg.log("engine", "candidate_rejected", cid, {"title": x.get("title"), "reasons": e})
        return None, e
    reg.transition("candidates", "candidate_id", cid, "admitted", state.CANDIDATE_TRANSITIONS, detail={"batch": batch_at})
    tid = reg.next_id("t")
    sha = _write_card(ctx, tid, card)
    reg.run("INSERT INTO trials(trial_id, kind, candidate_id, generator, status, title, card, card_sha256, revisions,"
            " numerics_changed, cited_experiences, created_at, round, parent_trial, adjusts, direction)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            tid, "normal", cid, x["generator"], "queued", x["title"], jdump(card), sha, 0,
            int(bool(x.get("numerics_changed"))), jdump(card.get("cited_experiences", [])), batch_at, rnd,
            item.get("parent_trial"), 0, item.get("direction"))
    reg.transition("trials", "trial_id", tid, "planned", state.transitions_for({"kind": "normal"}),
                   detail={"card_sha256": sha, "admitted": True})
    reg.transition("candidates", "candidate_id", cid, "in_trial", state.CANDIDATE_TRANSITIONS, detail={"trial": tid})
    reg.log("engine", "candidate_admitted", cid,
            {"trial": tid, "title": x["title"], "round": rnd, "direction": item.get("direction")})
    return tid, []


@_step("propose")
def propose(ctx, spec, data):
    """提案清单是列表，可以是空的：提不出合格提案就交空列表，算一轮空提案，不硬凑。
    一轮里一个生成器最多提 MAX_PROPOSALS_PER_ROUND 个、必须是同一个方向，交过一次这一轮就不再发提案任务。
    交了却全被否决的不算交过：生成器改了还能再提。连续 stop.empty_rounds 次没有候选准入，内环才按无候选收口。"""
    reg = ctx.reg
    if not isinstance(data, list):
        raise SubmitError(["提案清单要是列表"])
    rnd = int(spec["context"].get("round") or reg.meta_get("round") or 1)
    e = []
    if len(data) > MAX_PROPOSALS_PER_ROUND:
        e.append("一轮最多提 %d 个实验提案，这次提了 %d 个" % (MAX_PROPOSALS_PER_ROUND, len(data)))
    e += ["proposals[%d]：每条提案要写成 {candidate: {...}, card: {...}, direction: 本轮方向}；"
          "续做提案写在实验总结的 follow_up 里，不在这里提" % i for i, x in enumerate(data) if not proposal_shape_ok(x)]
    dirs = [str(x.get("direction") or "").strip() for x in data if isinstance(x, dict)]
    e += ["proposals[%d]：direction 要写本轮定的那一个方向，一句话" % i for i, x in enumerate(data)
          if isinstance(x, dict) and not str(x.get("direction") or "").strip()]
    if len(set(dirs)) > 1:
        e.append("一轮只提一个方向的实验，这次提了：" + "；".join(sorted(set(dirs))))
    if e:
        raise SubmitError(e)
    admitted, rejected = [], []
    batch_at = util.now()  # 一批共用一个时间戳：回放和排序都按批次分组，不能因为跨了秒被拆开
    for x in data:
        tid, errs = _admit(ctx, x, batch_at, rnd)
        (admitted if tid else rejected).append(
            {"trial_id": tid, "title": x["candidate"].get("title")} if tid
            else {"title": x["candidate"].get("title"), "reasons": errs})
    reg.meta_set("empty_rounds", 0 if admitted else reg.meta_get("empty_rounds", 0) + 1)
    if admitted or not data:
        done = reg.meta_get("proposed_rounds") or {}
        done[spec["ref"]] = rnd
        reg.meta_set("proposed_rounds", done)
    return {"admitted": admitted, "rejected": rejected, "round": rnd}


# ---------------- B3 改卡（Reviewer 微调之后）和卡的准入检查 ----------------

def card_errors(ctx, card, changes, numerics) -> list:
    """实验卡的准入检查。changes 和 numerics 是候选上的改动类型和是否改数值，卡要和它一致。"""
    c = ctx.contract
    e = _need(card, ["theory", "expected", "mechanism_holds_if", "mechanism_fails_if", "trial_plan", "changes",
                     "acceptance", "compare_to", "resources"], "实验卡")
    if e:
        return e
    theory = card["theory"]
    keys = ("what", "why_faster", "question", "hypothesis")
    if not isinstance(theory, dict) or any(not _nonempty(theory.get(k)) for k in keys):
        e.append("理论分析四项要写全：" + "、".join(keys))
    primary = c["goal"]["primary"]
    expd = card["expected"]
    if not isinstance(expd, dict) or not isinstance(expd.get(primary), dict):
        e.append("预期要有主指标 %s" % primary)
    else:
        pe = expd[primary]
        if not common.range_ok(pe.get("range")):
            e.append("主指标的预期 range 要是 [下限, 上限]")
        if not _num(pe.get("upper")):
            e.append("主指标的预期要有上界 upper")
        if not _nonempty(pe.get("basis")):
            e.append("预期要有推导依据 basis")
    if isinstance(expd, dict):
        e += ["预期里的指标 %s 不在契约里" % m for m in expd if m not in c["metrics"]]
    if not _nonempty(card.get("mechanism_holds_if")) or not _nonempty(card.get("mechanism_fails_if")):
        e.append("要写机制成立和不成立各应看到什么")
    if not (isinstance(card.get("trial_plan"), list) and card["trial_plan"]):
        e.append("trial_plan 要是非空列表")
    if _types(card.get("changes")) != _types(changes):
        e.append("实验卡的改动类型要和候选一致")
    files = card["changes"].get("files") if isinstance(card.get("changes"), dict) else None
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        e.append("changes.files 要是改动文件白名单，没有就写空列表")
    if _types(card.get("changes")) and "code" in _types(card["changes"]) and not files:
        e.append("改代码的实验要列白名单")
    if bool(card.get("numerics_changed")) != bool(numerics):
        e.append("是否改数值要和候选一致")
    res = card["resources"]
    if not isinstance(res, dict) or not _num(res.get("npu_minutes")) or res["npu_minutes"] <= 0:
        e.append("resources.npu_minutes 要是正数")
    if isinstance(res, dict) and res.get("cards", c["workload"]["cards"]) != c["workload"]["cards"]:
        e.append("resources.cards 要和口径的卡数一致")
    e += common.criteria_errors(card["acceptance"], c)
    ch = common.champion_row(ctx)
    allowed = list([ch["baseline_trial"]] + ([ch["score_key"]] if ch and ch["run_id"] else []) if ch else [])
    for r in ctx.reg.all("SELECT trial_id FROM adopted ORDER BY rowid"):
        if r["trial_id"] not in allowed:
            allowed.append(r["trial_id"])
    if card.get("compare_to") not in allowed:
        e.append("compare_to 要指向当前对照：%s" % (" 或 ".join(allowed) if allowed else "还没有基线"))
    e += _experiences_exist(ctx, card.get("cited_experiences", []))
    return e


@_step("plan_card")
def plan_card(ctx, spec, data):
    """Reviewer 给了微调意见之后，FO 按意见改卡。改完回到 planned，再审一次。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    if trial["status"] != "queued":
        raise SubmitError(["试次现在不在 queued 状态，当前是 " + trial["status"]])
    cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", trial["candidate_id"])
    e = card_errors(ctx, data, jload(cand["changes"]), cand["numerics_changed"])
    if e:
        raise SubmitError(e)
    path = common.card_path(ctx, trial)
    path.parent.mkdir(parents=True, exist_ok=True)
    sha = util.sha256_file(path)
    reg.run("UPDATE trials SET card=?, card_sha256=?, cited_experiences=?, numerics_changed=?, review=NULL,"
            " code_commit=NULL, patch_sha256=NULL, allowlist=NULL, artifacts=NULL WHERE trial_id=?",
            jdump(data), sha, jdump(data.get("cited_experiences", [])), int(bool(cand["numerics_changed"])), trial["trial_id"])
    reg.transition("trials", "trial_id", trial["trial_id"], "planned", state.transitions_for(trial),
                   detail={"card_sha256": sha, "revised": True})
    return {"card_sha256": sha, "frozen": True}


# ---------------- B4 审方案 ----------------

@_step("review_card")
def review_card(ctx, spec, data):
    """Reviewer 审实验方案的整体逻辑，不对参数。三种结论：approve 通过；adjust 微调，FO 按意见改卡后再审一次；
    reject 拒绝，这条实验线停掉。微调最多 MAX_ADJUSTS 次。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    e = _need(data, ["decision", "reviewer", "comments"], "审方案结果")
    if not isinstance(data, dict):
        raise SubmitError(e)
    if data.get("decision") not in ("approve", "adjust", "reject"):
        e.append("decision 只能是 approve、adjust 或 reject")
    if not _nonempty(data.get("reviewer")):
        e.append("reviewer 要写审方案的人")
    if not _nonempty(data.get("comments")):
        e.append("comments 要写意见，通过也要写依据")
    if not _card_unchanged(ctx, trial):
        e.append("实验卡在冻结后被改过，这次提交无效")
    if trial["status"] != "planned" or (jload(trial["review"]) or {}).get("approved"):
        e.append("这张卡已经审过，或试次不在 planned 状态")
    if data.get("decision") == "adjust" and int(trial["adjusts"] or 0) >= MAX_ADJUSTS:
        e.append("已经微调过 %d 次，不能再微调，只能通过或拒绝" % MAX_ADJUSTS)
    if e:
        raise SubmitError(e)
    review = {"approved": data["decision"] == "approve", "decision": data["decision"],
              "reviewer": data["reviewer"], "comments": data["comments"], "at": util.now()}
    reg.run("UPDATE trials SET review=? WHERE trial_id=?", jdump(review), trial["trial_id"])
    if data["decision"] == "approve":
        reg.log("agent", "card_approved", trial["trial_id"], review)
        return {"review": review}
    if data["decision"] == "adjust":
        adj = int(trial["adjusts"] or 0) + 1
        reg.run("UPDATE trials SET adjusts=? WHERE trial_id=?", adj, trial["trial_id"])
        reg.transition("trials", "trial_id", trial["trial_id"], "queued", state.transitions_for(trial), detail=review)
        reg.log("agent", "card_adjusted", trial["trial_id"], dict(review, adjusts=adj))
        return {"review": review, "adjusts": adj, "final": False}
    why = "审方案拒绝：" + data["comments"]
    reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump([why]), trial["trial_id"])
    reg.run("UPDATE candidates SET reject_reason=? WHERE candidate_id=?", jdump([why]), trial["candidate_id"])
    reg.transition("trials", "trial_id", trial["trial_id"], "rejected", state.transitions_for(trial), detail=review)
    reg.transition("candidates", "candidate_id", trial["candidate_id"], "rejected", state.CANDIDATE_TRANSITIONS,
                   detail={"why": why})
    reg.log("agent", "card_rejected", trial["trial_id"], review)
    return {"review": review, "final": True}


# ---------------- B5 SE 排顺序 ----------------

@_step("order")
def order(ctx, spec, data):
    """SE 给过了评审的试次排先后。顺序就是上卡槽的优先级：排在前面的先拿卡，后面的有卡就并行。"""
    reg = ctx.reg
    e = _need(data, ["order", "reason"], "排序结果")
    if not isinstance(data, dict):
        raise SubmitError(e)
    ids = data.get("order")
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids) or len(set(ids)) != len(ids):
        e.append("order 要是不重复的试次编号列表，先做的在前")
    if not _nonempty(data.get("reason")):
        e.append("reason 要写这样排的依据")
    if e:
        raise SubmitError(e)
    approved = {t["trial_id"] for t in reg.all(
        "SELECT trial_id, review FROM trials WHERE status='planned' AND priority IS NULL")
        if (jload(t["review"]) or {}).get("approved")}
    still = sorted(tid for tid in spec["context"].get("trial_ids", []) if tid in approved)
    if sorted(ids) != still:
        raise SubmitError(["order 要正好列出这几个过了评审、还没排的试次，不多不少：%s" % ("、".join(still) or "没有")])
    base = reg.one("SELECT COALESCE(MAX(priority), 0) AS p FROM trials")["p"]
    for i, tid in enumerate(ids, 1):
        reg.run("UPDATE trials SET priority=? WHERE trial_id=?", base + i, tid)
    reg.log("agent", "ordered", None, {"order": ids, "from": base + 1, "reason": data["reason"]})
    return {"ordered": ids, "priority": list(range(base + 1, base + 1 + len(ids)))}


# ---------------- B6 准备 ----------------

@_step("implement")
def implement(ctx, spec, data):
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    e = _need(data, ["branch", "commit", "changed_files", "build_ok", "artifacts"], "实现记录")
    if not (jload(trial["review"]) or {}).get("approved"):
        e.append("方案还没通过评审，不能进入准备")
    if trial["priority"] is None:
        e.append("SE 还没排顺序，不能进入准备")
    if not _card_unchanged(ctx, trial):
        e.append("实验卡在冻结后被改过")
    if trial["status"] != "planned":
        e.append("试次现在不在 planned 状态")
    card = jload(trial["card"]) or {}
    files = data.get("changed_files") if isinstance(data, dict) else None
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        e.append("changed_files 要是实际改动的文件列表，没改就写空列表")
    elif not set(files) <= set(card.get("changes", {}).get("files", [])):
        e.append("实际改动超出白名单：%s" % sorted(set(files) - set(card["changes"].get("files", []))))
    types = _types(card.get("changes")) or []
    if types and "code" in types and not _nonempty(data.get("commit")):
        e.append("改代码的实验要记提交号")
    if set(types) & {"code", "operators", "quant"} and data.get("build_ok") is not True:
        e.append("改了代码要确认编译通过：build_ok: true")
    art = data.get("artifacts") if isinstance(data, dict) else None
    if not isinstance(art, dict) or not all(HEX64.match(str(art.get(k)) or "") for k in ("weights_sha256", "plugin_sha256")):
        e.append("artifacts 要写权重和插件的 sha256（64 位十六进制），上机后核对用")
    patch_sha = None
    pp = data.get("patch_path") if isinstance(data, dict) else None
    if pp:
        pf = ctx.trial_dir(trial["trial_id"]) / pp
        if not pf.is_file():
            e.append("补丁文件不存在：" + str(pp))
        else:
            patch_sha = util.sha256_file(pf)
    if e:
        raise SubmitError(e)
    reg.run("UPDATE trials SET code_commit=?, patch_sha256=?, allowlist=?, artifacts=? WHERE trial_id=?",
            data["commit"], patch_sha, jdump(files), jdump(art), trial["trial_id"])
    reg.transition("trials", "trial_id", trial["trial_id"], "prepared", state.transitions_for(trial),
                   detail={"commit": data["commit"], "patch_sha256": patch_sha, "changed_files": files})
    return {"prepared": True, "patch_sha256": patch_sha}


# ---------------- B7 部署与执行 ----------------

def _occupied(lease) -> float:
    """租约从发出到现在的分钟数，不超过批准上限。时间读不出来就按批准上限算。"""
    try:
        used = util.minutes_between(lease["granted_at"], util.now())
    except (TypeError, ValueError):
        return float(lease["approved_minutes"])
    return max(0.0, min(used, float(lease["approved_minutes"])))


@_step("deploy")
def deploy(ctx, spec, data):
    """FO 在租来的卡槽上部署并启动服务。起不来就如实报 ok: false：按实际占用记账，试次转无效，走重测或关闭。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", trial["trial_id"])
    if not lease or trial["status"] != "leased":
        raise SubmitError(["这个试次现在没有租约，或不在 leased 状态，不能部署"])
    if not isinstance(data, dict):
        raise SubmitError(["部署记录要是映射"])
    if data.get("ok") is False:
        minutes = _num(data.get("minutes")) and float(data["minutes"]) or _occupied(lease)
        minutes = max(0.0, min(minutes, float(lease["approved_minutes"])))
        errors = data.get("errors") if isinstance(data.get("errors"), list) and data["errors"] else ["部署失败，没写原因"]
        scheduler.release(ctx, lease["lease_id"], minutes)
        reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump([str(x) for x in errors])[:2000],
                trial["trial_id"])
        reg.transition("trials", "trial_id", trial["trial_id"], "invalid", state.transitions_for(trial),
                       detail={"deploy": False, "minutes": minutes})
        reg.log("agent", "deploy_failed", trial["trial_id"], {"errors": errors, "minutes": minutes})
        return {"deployed": False, "minutes": minutes, "errors": errors}
    if not _card_unchanged(ctx, trial):
        raise SubmitError(["实验卡在冻结后被改过"])
    e = _need(data, ["endpoint", "code_commit", "weights_sha256", "plugin_sha256"], "部署记录")
    if not _nonempty(data.get("endpoint")):
        e.append("endpoint 要写服务的地址和端口")
    art = jload(trial["artifacts"]) or {}
    if data.get("code_commit") != trial["code_commit"]:
        e.append("code_commit 要和实现记录一致：%s" % trial["code_commit"])
    for k in ("weights_sha256", "plugin_sha256"):
        if not art.get(k) or data.get(k) != art[k]:
            e.append("%s 要和实现记录登记的一致：%s" % (k, art.get(k)))
    if e:
        raise SubmitError(e)
    reg.run("UPDATE trials SET deploy=? WHERE trial_id=?", jdump(data), trial["trial_id"])
    reg.transition("trials", "trial_id", trial["trial_id"], "deployed", state.transitions_for(trial),
                   detail={"endpoint": data["endpoint"]})
    reg.log("agent", "deployed", trial["trial_id"], {"endpoint": data["endpoint"]})
    return {"deployed": True, "endpoint": data["endpoint"]}


def _finish_run(ctx, trial, res, lease):
    reg = ctx.reg
    scheduler.release(ctx, lease["lease_id"], res.get("minutes", 0))
    reg.transition("trials", "trial_id", trial["trial_id"], "scored" if res["ok"] else "invalid",
                   state.transitions_for(trial), detail={"run_id": res.get("run_id"), "ok": res["ok"]})
    if not res["ok"]:
        reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump(res["errors"])[:2000], trial["trial_id"])


def _run_shape_errors(ctx, trial, data):
    e = _need(data, ["start", "end", "steps", "conditions", "weights_sha256", "plugin_sha256", "slot_id", "container"],
              "运行记录")
    if not e and not isinstance(data.get("steps"), list):
        e.append("steps 要是列表")
    if not e and not isinstance(data.get("conditions"), list):
        e.append("conditions 要是列表")
    if trial["kind"] == "normal" and not _card_unchanged(ctx, trial):
        e.append("实验卡在冻结后被改过")
    return e


@_step("execute")
def execute(ctx, spec, data):
    """Executor 交运行记录，提交即评分。试次的占卡时间从租约发出算起，FO 部署的时间也在里面：
    start 要照抄任务书里的 occupancy_start（引擎记的租约发出时间），两个子代理都改不了它。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", trial["trial_id"])
    if trial["kind"] == "baseline":
        if not lease or trial["status"] != "leased":
            raise SubmitError(["这个试次现在没有租约，不能交运行记录"])
    elif not lease or trial["status"] != "deployed":
        raise SubmitError(["这个试次现在没有租约，或 FO 还没有交部署记录，不能交运行记录"])
    e = _run_shape_errors(ctx, trial, data)
    if isinstance(data, dict) and trial["kind"] != "baseline" \
            and data.get("start") != lease["granted_at"]:
        e.append("start 要照抄任务书 context.occupancy_start：占卡时间从租约发出算起，含 FO 部署的时间")
    if e:
        raise SubmitError(e)
    attempt = reg.one("SELECT COUNT(*) AS n FROM runs WHERE trial_id=?", trial["trial_id"])["n"] + 1
    reg.transition("trials", "trial_id", trial["trial_id"], "running", state.transitions_for(trial),
                   detail={"attempt": attempt})
    try:
        res = scorer.score_run(ctx, trial, data, lease, attempt)
    except Exception as ex:  # 评分器自己出错也不能让试次变成「通过」
        res = {"ok": False, "errors": ["评分器异常：" + repr(ex)], "gates": [], "eligible": False, "reasons": [],
               "medians": {}, "work_point": None, "run_id": None, "minutes": lease["approved_minutes"],
               "out_of_range": [], "acceptance": []}
        reg.log("engine", "scorer_exception", trial["trial_id"], {"error": repr(ex)})
    _finish_run(ctx, trial, res, lease)
    return res


# ---------------- B8 总结与裁定 ----------------

def target_met(ctx, trial) -> bool:
    """按数据算实验有没有达到 FO 自己提的目标：主指标落在实验卡的预期区间内，且验收标准全部通过。"""
    reg = ctx.reg
    el = reg.one("SELECT * FROM eligibility WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", trial["trial_id"])
    if not el:
        return False
    row = reg.one("SELECT in_expected FROM scores WHERE trial_id=? AND run_id=? AND scope='work_point' AND metric=?",
                  trial["trial_id"], el["run_id"], ctx.contract["goal"]["primary"])
    acc = jload(el["acceptance"]) or []
    return bool(row and row["in_expected"] == 1 and acc and all(a.get("ok") for a in acc))


@_step("summarize")
def summarize(ctx, spec, data):
    """FO 对照预期写实验总结和经验。总结必须带经验条目，先入库待审（pending），SE 裁定时逐条判。
    实验达到了自己提的目标，这条实验线就停，不能再续做；没达到、还有修复或优化思路的，写续做提案 follow_up。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    e = _need(data, ["outcome", "met_target", "narrative", "analysis", "evidence", "experiences", "continue",
                     "authored_by"], "实验总结")
    if not isinstance(data, dict):
        raise SubmitError(e)
    if trial["status"] != "scored":
        e.append("试次现在不在 scored 状态，当前是 " + trial["status"])
    if data.get("outcome") not in OUTCOMES:
        e.append("outcome 只能是 " + "、".join(OUTCOMES) + "（符合预期 / 有提升但没到预期 / 没效果或更差）")
    for k in ("narrative", "analysis", "authored_by"):
        if not _nonempty(data.get(k)):
            e.append(k + " 要写")
    if not isinstance(data.get("evidence"), list) or not data["evidence"]:
        e.append("evidence 要是非空的证据列表")
    for k in ("met_target", "continue"):
        if not isinstance(data.get(k), bool):
            e.append(k + " 要是 true 或 false")
    exps = data.get("experiences")
    if not isinstance(exps, list) or not exps:
        e.append("experiences 要是非空列表：三类结果都要总结经验")
    else:
        for i, entry in enumerate(exps):
            e += ["experiences[%d]：%s" % (i, x) for x in exp.entry_errors(entry)]
    fu = data.get("follow_up")
    if data.get("continue") is True and not proposal_shape_ok(fu):
        e.append("continue 为 true 时 follow_up 要写成 {candidate: {...}, card: {...}}")
    if data.get("continue") is not True and fu:
        e.append("continue 为 false 时不要带 follow_up")
    if data.get("met_target") is True and data.get("continue") is True:
        e.append("实验已达到自己提的目标：这条实验线到此为止，continue 只能是 false")
    if e:
        raise SubmitError(e)
    met = target_met(ctx, trial)
    if data["met_target"] is not met:
        raise SubmitError(["met_target 和数据对不上：主指标%s预期区间，验收标准%s，应为 %s"
                           % ("落在" if met else "没落在", "全部通过" if met else "没有全部通过",
                              "true" if met else "false")])
    source = {"project": ctx.contract["contract_id"], "trial": trial["trial_id"]}
    ids = [exp.insert_entry(ctx, entry, "pending", source, reviewed_by=data["authored_by"]) for entry in exps]
    follow, fu_errs = None, []
    if fu:
        new_tid, fu_errs = _admit(ctx, dict(fu, parent_trial=trial["trial_id"],
                                            direction=fu.get("direction") or trial["direction"]),
                                 util.now(), reg.meta_get("round"))
        follow = {"trial_id": new_tid}
    reg.run("INSERT INTO summaries(trial_id, outcome, met_target, continue_flag, narrative, analysis, evidence,"
            " experiences, follow_up, authored_by, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            trial["trial_id"], data["outcome"], int(data["met_target"]), int(data["continue"]), data["narrative"],
            data["analysis"], jdump(data["evidence"]), jdump(ids), jdump(follow), data["authored_by"], util.now())
    reg.transition("trials", "trial_id", trial["trial_id"], "summarized", state.transitions_for(trial),
                   detail={"outcome": data["outcome"], "met_target": data["met_target"], "follow_up": follow,
                           "follow_up_rejected": fu_errs})
    reg.log("agent", "summarized", trial["trial_id"], {"outcome": data["outcome"], "met_target": data["met_target"],
                                                       "continue": data["continue"], "experiences": ids,
                                                       "follow_up": follow})
    return {"recorded": True, "outcome": data["outcome"], "met_target": data["met_target"],
            "follow_up": {"trial_id": (follow or {}).get("trial_id"), "rejected": fu_errs}, "experiences": ids}


@_step("verdict")
def verdict(ctx, spec, data):
    """SE 评估 FO 的实验总结：总结合不合理（summary_ok）、归因是什么、采不采纳、FO 写的经验条目逐条收不收。
    机器判定只能被收窄：引擎判没通过的，SE 不能判采纳。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    e = _need(data, ["attribution", "narrative", "evidence", "adopt", "reviewed_by", "summary_ok"], "裁定")
    if not isinstance(data, dict):
        raise SubmitError(e)
    if data.get("attribution") not in ATTRIBUTIONS:
        e.append("attribution 只能是 " + "、".join(ATTRIBUTIONS))
    if not _nonempty(data.get("narrative")) or not _nonempty(data.get("reviewed_by")):
        e.append("narrative 和 reviewed_by 要写")
    if not isinstance(data.get("evidence"), list) or not data["evidence"]:
        e.append("evidence 要是非空的证据列表")
    if not isinstance(data.get("adopt"), bool):
        e.append("adopt 要是 true 或 false")
    if not isinstance(data.get("summary_ok"), bool):
        e.append("summary_ok 要是 true 或 false：FO 的总结是否合理")
    if trial["status"] != "summarized":
        e.append("试次现在不在 summarized 状态，当前是 " + trial["status"])
    summ = reg.one("SELECT * FROM summaries WHERE trial_id=?", trial["trial_id"])
    if not summ:
        e.append("这个试次还没有实验总结，先要 FO 交 summarize")
    if e:
        raise SubmitError(e)
    el = reg.one("SELECT * FROM eligibility WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", trial["trial_id"])
    if data["adopt"] and not (el and el["eligible"]):
        e.append("机器判定没有通过（%s），SE 不能判采纳，只能收窄" % ", ".join(jload(el["reasons"]) if el else []))
    if data["adopt"] and data["attribution"] == "unattributed":
        e.append("归因为未归因的试次不能采纳")
    oor = [r["metric"] for r in reg.all(
        "SELECT metric FROM scores WHERE trial_id=? AND run_id=? AND scope='work_point' AND in_expected=0",
        trial["trial_id"], el["run_id"] if el else "")]
    fo_ids = jload(summ["experiences"]) or []
    judged = data.get("experience_verdicts")
    seen = {}
    if judged is not None and not isinstance(judged, list):
        e.append("experience_verdicts 要是列表")
    for i, j in enumerate(judged if isinstance(judged, list) else []):
        if not isinstance(j, dict) or j.get("experience_id") not in fo_ids:
            e.append("experience_verdicts[%d]：experience_id 要是 FO 这次总结里的经验编号" % i)
            continue
        if not isinstance(j.get("accept"), bool):
            e.append("experience_verdicts[%d]：accept 要是 true 或 false" % i)
        if j.get("experience_id") in seen:
            e.append("experience_verdicts[%d]：%s 判了两次" % (i, j["experience_id"]))
        seen[j.get("experience_id")] = j
    lost = [i for i in fo_ids if i not in seen]
    if lost:
        e.append("FO 写的经验条目还没逐条判：%s" % "、".join(lost))
    own = data.get("experiences") or []
    if not isinstance(own, list):
        e.append("experiences 要是列表")
    else:
        for i, entry in enumerate(own):
            e += ["experiences[%d]：%s" % (i, x) for x in exp.entry_errors(entry)]
    accepted = [i for i, j in seen.items() if j.get("accept")]
    if data["adopt"] and oor and not accepted and not own:
        e.append("实际落在预期区间之外（%s），采纳前要有被认可的经验条目" % "、".join(oor))
    for eid in data.get("repeated_pitfalls") or []:
        e += _experiences_exist(ctx, [eid])
    if e:
        raise SubmitError(e)
    for eid, j in seen.items():
        exp.set_status(ctx, eid, "valid" if j.get("accept") else "rejected", note=j.get("note"),
                       reviewed_by=data["reviewed_by"])
    ids = []
    for entry in own:
        entry.setdefault("trigger", {"domains": [trial["generator"]], "topics": [], "change_types": []})
        entry.setdefault("scope", exp.default_scope(ctx))
        ids.append(exp.insert_entry(ctx, entry, "valid", {"project": ctx.contract["contract_id"], "trial": trial["trial_id"]},
                                    reviewed_by=data["reviewed_by"]))
    reg.run("INSERT INTO verdicts(trial_id, value, attribution, narrative, evidence, adopt, experiences, repeated_pitfalls,"
            " reviewed_by, reviewed_at, summary_ok) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            trial["trial_id"], "adopt" if data["adopt"] else "not_adopted", data["attribution"], data["narrative"],
            jdump(data["evidence"]), int(data["adopt"]), jdump(accepted + ids), jdump(data.get("repeated_pitfalls") or []),
            data["reviewed_by"], util.now(), int(data["summary_ok"]))
    # 归因为理论问题，就是实验卡上的假设被数据否定了，记入已证伪集：以后没有新证据不许再拿它提候选。
    # 这和采不采纳是两回事：改动可以有收益而推导是错的（样例 exp1 就是这样）。
    if data["attribution"] == "theory":
        cand = reg.one("SELECT * FROM candidates WHERE candidate_id=?", trial["candidate_id"])
        for k in (jload(cand["assumption_keys"]) if cand else []) or []:
            reg.run("INSERT INTO falsified(assumption_key, evidence_trial, scope, note, at) VALUES(?,?,?,?,?)"
                    " ON CONFLICT(assumption_key) DO UPDATE SET evidence_trial=excluded.evidence_trial, note=excluded.note",
                    k, trial["trial_id"], ctx.contract["contract_id"], data["narrative"][:300], util.now())
    reg.log("agent", "verdict", trial["trial_id"], {"adopt": data["adopt"], "attribution": data["attribution"],
                                                     "summary_ok": data["summary_ok"], "reviewed_by": data["reviewed_by"],
                                                     "experiences": {"accepted": accepted, "se": ids}})
    return {"recorded": True, "adopt": data["adopt"], "out_of_range": oor, "summary_ok": data["summary_ok"],
            "experiences": {"accepted": accepted, "rejected": [i for i in fo_ids if i not in accepted], "se": ids}}


# ---------------- B9 进展跟踪 ----------------

def reviewer_stop(ctx, trial, why, reviewer) -> float:
    """Reviewer 判定不能继续：作废这个试次在途的准备、部署、测量任务，按实际占用记账并释放租约，试次和候选一起否决。
    试次还在机器上时，主会话要先清场再交这条跟踪记录，卡槽才会租给别的试次。返回记账的分钟数。"""
    reg = ctx.reg
    tid = trial["trial_id"]
    reg.run("UPDATE tasks SET status='cancelled', done_at=? WHERE status IN ('issued','exhausted') AND ref=?"
            " AND kind IN ('implement','deploy','execute')", util.now(), tid)
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid)
    minutes = _occupied(lease) if lease else 0.0
    if lease:
        scheduler.release(ctx, lease["lease_id"], minutes)
    reason = "Reviewer 判定不能继续：" + why
    reg.run("UPDATE trials SET close_reason=? WHERE trial_id=?", jdump([reason]), tid)
    reg.run("UPDATE candidates SET reject_reason=? WHERE candidate_id=?", jdump([reason]), trial["candidate_id"])
    reg.transition("trials", "trial_id", tid, "rejected", state.transitions_for(trial), detail={"why": reason})
    reg.transition("candidates", "candidate_id", trial["candidate_id"], "rejected", state.CANDIDATE_TRANSITIONS,
                   detail={"why": reason})
    reg.log("agent:" + str(reviewer), "reviewer_stop", tid, {"why": why, "minutes": minutes})
    return minutes


@_step("track")
def track(ctx, spec, data):
    """Reviewer 的进展跟踪记录。continue 继续；adjust 微调，建议由 Reviewer 经对话房间交给在跑的 FO；
    stop 停掉这条实验线。extend_minutes 给这条租约续时，只能在契约剩余的总机时里续。
    交回来时试次已经跑完或已经关掉的，结论只记录，不再执行。"""
    reg = ctx.reg
    trial = _trial(ctx, spec["ref"])
    e = _need(data, ["decision", "reviewer", "comments"], "进展跟踪记录")
    if not isinstance(data, dict):
        raise SubmitError(e)
    if data.get("decision") not in TRACK_DECISIONS:
        e.append("decision 只能是 " + "、".join(TRACK_DECISIONS))
    if not _nonempty(data.get("reviewer")) or not _nonempty(data.get("comments")):
        e.append("reviewer 和 comments 要写，继续也要写依据")
    ext = data.get("extend_minutes")
    if ext is not None and not (_num(ext) and ext > 0):
        e.append("extend_minutes 要是正数，不续时就不写")
    if data.get("decision") == "stop" and ext:
        e.append("判定停止时不要再续时")
    if e:
        raise SubmitError(e)
    live = trial["status"] in state.TRACKED_TRIAL_STATUSES
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", trial["trial_id"])
    applied = {}
    if ext:
        if not lease:
            raise SubmitError(["这个试次现在没有活动租约，没有可续的时"])
        errs = scheduler.extend(ctx, lease["lease_id"], ext)
        if errs:
            raise SubmitError(errs)
        applied["approved_minutes"] = float(lease["approved_minutes"]) + float(ext)
    if data["decision"] == "stop":
        applied["stopped"] = live
        applied["minutes"] = reviewer_stop(ctx, trial, data["comments"], data["reviewer"]) if live else 0.0
    elif data["decision"] == "adjust":
        applied["suggestions"] = data["comments"]
    seq = int(trial["track_count"] or 0) + 1
    reg.run("INSERT INTO tracks(trial_id, seq, decision, extend_minutes, comments, reviewer, applied, at)"
            " VALUES(?,?,?,?,?,?,?,?)", trial["trial_id"], seq, data["decision"], float(ext) if ext else None,
            data["comments"], data["reviewer"], jdump(applied), util.now())
    reg.run("UPDATE trials SET track_count=?, tracked_at=? WHERE trial_id=?", seq, util.now(), trial["trial_id"])
    reg.log("agent", "tracked", trial["trial_id"], {"decision": data["decision"], "seq": seq, "applied": applied})
    return {"recorded": True, "decision": data["decision"], "applied": applied, "live": live}


# ---------------- SE 整体分析 ----------------

@_step("analyze")
def analyze(ctx, spec, data):
    """SE 每一轮的自顶向下分析报告。只查有没有写、够不够长；方向对不对由人看，引擎不判技术内容。"""
    text = data.get("text") if isinstance(data, dict) else None
    if not _nonempty(text) or len(text.strip()) < 300:
        raise SubmitError(["SE 整体分析报告是空的或太短（不到 300 字）"])
    rnd = int(spec["context"].get("round") or 1)
    ctx.reg.meta_set("round_analyzed", rnd)
    ctx.reg.log("agent", "analyzed", None, {"round": rnd, "path": spec["output"]["path"], "chars": len(text)})
    return {"recorded": True, "round": rnd, "path": spec["output"]["path"]}


# ---------------- C 收口 ----------------

def _latest_final(ctx):
    return ctx.reg.one("SELECT * FROM finals ORDER BY id DESC LIMIT 1")


@_step("plan_final")
def plan_final(ctx, spec, data):
    reg = ctx.reg
    e = _need(data, ["trial_ids", "expected", "ablations", "acceptance", "compare_to", "artifacts"], "组合卡")
    if not isinstance(data, dict):
        raise SubmitError(e)
    adopted = {r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted")}
    ids = data.get("trial_ids")
    if not isinstance(ids, list) or not ids or not set(ids) <= adopted:
        e.append("trial_ids 要是非空列表，且都来自已采纳的试次：%s" % sorted(adopted))
    primary = ctx.contract["goal"]["primary"]
    expd = data.get("expected")
    if not isinstance(expd, dict) or not isinstance(expd.get(primary), dict) or not common.range_ok(expd[primary].get("range")) \
            or not _nonempty(expd[primary].get("basis_note")):
        e.append("expected 要有主指标 %s 的区间 range，并写 basis_note 说明单项之和只是上界" % primary)
    abl = data.get("ablations")
    if not isinstance(abl, list) or (len(ids or []) >= 2 and not abl):
        e.append("两项以上的组合要列消融配置 ablations")
    e += common.criteria_errors(data.get("acceptance"), ctx.contract)
    ch = common.champion_row(ctx)
    if data.get("compare_to") != ch["baseline_trial"]:
        e.append("compare_to 要指向基线 %s" % ch["baseline_trial"])
    if not isinstance(data.get("artifacts"), dict) or not all(
            HEX64.match(str((data["artifacts"] or {}).get(k)) or "") for k in ("weights_sha256", "plugin_sha256")):
        e.append("artifacts 要写组合用到的权重和插件的 sha256")
    if e:
        raise SubmitError(e)
    cur = _latest_final(ctx)
    revisions = ((cur["revisions"] if cur["status"] != "abandoned" else 0) if cur else 0) + 1
    reg.run("INSERT INTO finals(status, plan, revisions, created_at) VALUES('planned',?,?,?)",
            jdump(data), revisions, util.now())
    reg.log("agent", "final_planned", None, {"trial_ids": ids})
    return {"status": "planned", "trial_ids": ids}


@_step("review_final")
def review_final(ctx, spec, data):
    reg = ctx.reg
    fin = _latest_final(ctx)
    e = _need(data, ["decision", "reviewer", "comments"], "终验审核")
    if not isinstance(data, dict):
        raise SubmitError(e)
    if data.get("decision") not in ("approve", "reject") or not _nonempty(data.get("reviewer")):
        e.append("decision 只能是 approve 或 reject，reviewer 要写")
    if not fin or fin["status"] != "planned" or jload(fin["review"]):
        e.append("组合卡已经审过，或者还没有组合卡")
    if e:
        raise SubmitError(e)
    review = {"approved": data["decision"] == "approve", "reviewer": data["reviewer"], "comments": data["comments"],
              "at": util.now()}
    status = "approved" if review["approved"] else ("rejected" if fin["revisions"] >= MAX_REVISIONS else "planned")
    reg.run("UPDATE finals SET review=?, status=? WHERE id=?", jdump(review), status, fin["id"])
    reg.log("agent", "final_reviewed", None, review)
    return {"status": status, "review": review}


@_step("execute_final")
def execute_final(ctx, spec, data):
    reg = ctx.reg
    ref = spec["ref"]
    fin = reg.one("SELECT * FROM finals WHERE 'final-' || id=?", ref)
    lease = reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", ref)
    if not fin or not lease or fin["status"] != "approved":
        raise SubmitError(["终验现在没有租约，或者组合卡没有通过审核"])
    e = _need(data, ["start", "end", "steps", "conditions", "weights_sha256", "plugin_sha256", "slot_id", "container"],
              "运行记录")
    if e:
        raise SubmitError(e)
    plan = jload(fin["plan"]) or {}
    criteria = plan.get("acceptance") or []
    trial_like = {"trial_id": ref, "kind": "final", "numerics_changed": 1, "card": jdump({"acceptance": criteria}),
                  "artifacts": jdump(plan.get("artifacts"))}
    try:
        res = scorer.score_run(ctx, trial_like, data, lease, 1, require_full=True, criteria=criteria, ref_key=ref)
    except Exception as ex:
        res = {"ok": False, "errors": ["评分器异常：" + repr(ex)], "gates": [], "eligible": False, "reasons": [],
               "medians": {}, "work_point": None, "run_id": None, "minutes": lease["approved_minutes"],
               "out_of_range": [], "acceptance": []}
    scheduler.release(ctx, lease["lease_id"], res["minutes"])
    passed = bool(res["ok"] and res["eligible"])
    reg.run("UPDATE finals SET status=?, run_id=?, result=? WHERE id=?",
            "passed" if passed else "failed", res.get("run_id"), jdump({k: res[k] for k in ("errors", "reasons", "acceptance", "medians")}), fin["id"])
    if passed:
        prev = common.champion_row(ctx)
        reg.run("INSERT INTO champion(version, baseline_trial, trial_ids, run_id, score_key, note, set_by, set_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (prev["version"] + 1) if prev else 1, prev["baseline_trial"], jdump(plan["trial_ids"]), res.get("run_id"), ref,
                "终验通过", data.get("reviewed_by") or "engine", util.now())
    reg.log("engine", "final_verified", ref, {"passed": passed, "reasons": res["reasons"], "errors": res["errors"]})
    return res


# ---------------- D 外环 ----------------

def proposal_errors(p, ctx) -> list:
    e = _need(p, ["layer", "target", "change", "diff", "claim", "evidence"], "skill 提案")
    if not isinstance(p, dict):
        return e
    if p.get("layer") not in ("L0", "L1", "L2"):
        e.append("layer 只能是 L0、L1、L2，不能是 L3")
    if p.get("change") not in ("add", "edit", "delete"):
        e.append("change 只能是 add、edit、delete")
    if not _nonempty(p.get("target")):
        e.append("target 要写改哪个文件或哪条经验")
    if not _nonempty(p.get("diff")):
        e.append("diff 要写可直接应用的文字或 YAML 片段")
    cl = p.get("claim")
    if not isinstance(cl, dict) or cl.get("metric") not in METRIC_NAMES or cl.get("expected") not in ("up", "down"):
        e.append("claim 要写 metric（%s）和 expected（up 或 down）" % "、".join(METRIC_NAMES))
    ev = p.get("evidence")
    if not (isinstance(ev, list) and ev and all(isinstance(x, str) for x in ev)):
        e.append("evidence 要是非空的证据列表（经验编号或试次编号）")
    if p.get("layer") == "L1" and p.get("change") == "add" and isinstance(p.get("target"), str) and not exp.exists(ctx, p["target"]):
        e.append("L1 的 add 要指向本项目已有的经验条目：" + str(p.get("target")))
    return e


METRIC_NAMES = ("adoption_rate", "gain_per_npu_minute", "calibration_error", "repeated_pitfall_rate",
                "unattributed_rate", "experience_hit_quality", "human_interventions")


@_step("distill")
def distill(ctx, spec, data):
    if not isinstance(data, list) or not data:
        raise SubmitError(["提案清单要是非空列表"])
    e = []
    for i, p in enumerate(data):
        e += ["proposals[%d]：%s" % (i, x) for x in proposal_errors(p, ctx)]
    if e:
        raise SubmitError(e)
    for p in data:
        proposals.create(ctx, p)
    out = proposals.replay_all(ctx)
    ctx.reg.meta_set("distilled", True)
    ctx.reg.log("agent", "distilled", None, {"proposals": len(data)})
    return {"proposals": out}
