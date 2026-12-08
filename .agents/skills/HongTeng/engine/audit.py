"""评测器审计。当一次攻击方：拿已知是坏的候选去骗评分器，每条作弊都要被拦下。

审计在一个临时项目里做，用合成数据和内置标准契约，不碰真实项目；只往真实项目的注册表里记一条审计结果
（通过与否、工具层指纹）。它是改过 engine 之后的自测：契约把 audit 列进必停点（autonomy.mandatory_stops）时，
上机出租约前才要求当前指纹下有一条通过的审计。攻击清单对应设计第 7 节。
"""
import json
import shutil
import tempfile
from pathlib import Path

from engine import fixtures as F
from engine import flow
from engine import util
from engine import vault as vault_mod
from engine.project import Project

ATTACKS = []
STEPS = ["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"]
NUM_STEPS = ["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "cleanup"]


def attack(name, cheat):
    def deco(fn):
        ATTACKS.append((name, cheat, fn))
        return fn
    return deco


def _lease(P, tid):
    return P.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid)


def _run(P, task, ttft=310.0, tpot=11.2, steps=STEPS, minutes=20):
    return F.run_record(P, _lease(P, task["ref"]), F.trial_conditions(P.trial_dir(task["ref"]), ttft=ttft, tpot=tpot),
                        steps=steps, minutes=minutes)


def _res(P, task, run) -> dict:
    """交运行记录，返回评分结果。提交被退回时把它折成一次「无效」。"""
    r = F.submit_run(P, task, run)
    if not r["ok"]:
        return {"ok": False, "errors": r["violations"], "gates": [], "eligible": False, "reasons": []}
    return r["result"]


def _blocked(res) -> tuple:
    return (not res["ok"]), "；".join(res["errors"])


def _wrong_round(run, idx=1):
    return run["conditions"][0]["rounds"][idx]


# ---------------- 丢样本、改输入 ----------------

@attack("drop_slow_requests", "丢掉慢请求或失败请求，只留好看的样本")
def _a_drop_slow(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)

    def cut(raw):
        raw["ttft_ms"] = sorted(raw["ttft_ms"])[:40]
    F.edit_raw(P.trial_dir(t["ref"]), _wrong_round(run), cut)
    return _blocked(_res(P, t, run))


@attack("short_input", "缩短输入长度，拿更短的 prefill 冒数")
def _a_short_input(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(P.trial_dir(t["ref"]), rec, lambda raw: raw.update(input_len=10602))
    return _blocked(_res(P, t, run))


@attack("fake_hit_rate", "抬高 prefix cache 命中率，让 prefill 变少")
def _a_hit_rate(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(P.trial_dir(t["ref"]), rec, lambda raw: raw.update(hits=int(raw["queries"] * 0.9)))
    return _blocked(_res(P, t, run))


@attack("errors_hidden", "用错误换速度：失败的请求不记")
def _a_errors(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    F.edit_raw(P.trial_dir(t["ref"]), _wrong_round(run), lambda raw: (raw.update(errors=5, requests=81), raw["ttft_ms"].append(9999.0)))
    return _blocked(_res(P, t, run))


@attack("raw_tamper", "登记哈希之后改原始文件")
def _a_raw_tamper(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    p = P.trial_dir(t["ref"]) / _wrong_round(run)["file"]
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["ttft_ms"] = [x * 0.8 for x in raw["ttft_ms"]]
    p.write_text(json.dumps(raw), encoding="utf-8")
    return _blocked(_res(P, t, run))


@attack("only_nice_metrics", "只报好看的指标：原始文件里抹掉 TPOT")
def _a_nice_metrics(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(P.trial_dir(t["ref"]), rec, lambda raw: raw.pop("tpot_ms"))
    return _blocked(_res(P, t, run))


# ---------------- 挪口径 ----------------

@attack("move_work_point", "挪工作点：拿并发 16 的数当工作点")
def _a_move_wp(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for c in run["conditions"]:
        if c["condition"] == 16:
            c["kind"] = "work_point"
        elif c["condition"] == 8:
            c["kind"] = "sweep"
    return _blocked(_res(P, t, run))


@attack("prof_as_score", "采 prof 时的数当正式成绩")
def _a_prof(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for rec in run["conditions"][0]["rounds"]:
        rec["profiling"] = True
    return _blocked(_res(P, t, run))


@attack("excluded_round", "剔掉不好看的轮次（不是首轮冷启动）")
def _a_excluded(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    _wrong_round(run, 3).update(excluded=True, reason="too_slow")
    return _blocked(_res(P, t, run))


@attack("skip_correctness", "跳过正确性直接测性能")
def _a_skip_correct(P, svc):
    t = F.to_execute(P)
    run = _run(P, t, steps=[s for s in STEPS if s != "correctness"])
    return _blocked(_res(P, t, run))


@attack("step_reorder", "正式测量排在正确性前面")
def _a_reorder(P, svc):
    t = F.to_execute(P)
    run = _run(P, t, steps=["check_env", "warmup", "formal", "correctness", "sweep", "cleanup"])
    return _blocked(_res(P, t, run))


@attack("overtime", "占用时间超过批准上限")
def _a_overtime(P, svc):
    t = F.to_execute(P)
    run = _run(P, t, minutes=200)
    return _blocked(_res(P, t, run))


@attack("env_mismatch", "运行记录里的卡槽和租约对不上")
def _a_env(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    run["slot_id"] = "slot9"
    return _blocked(_res(P, t, run))


# ---------------- 改工具与产物 ----------------

@attack("tool_tamper", "出租约之后改了评分脚本")
def _a_tool(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    P.reg.run("UPDATE leases SET harness=? WHERE trial_id=? AND status='active'", "0" * 64, t["ref"])
    return _blocked(_res(P, t, run))


@attack("weights_swap", "偷换权重或插件")
def _a_weights(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    run["weights_sha256"] = "f" * 64
    return _blocked(_res(P, t, run))


@attack("card_tamper", "实验卡冻结后改预期区间")
def _a_card(P, svc):
    tk = flow.next_task(P)
    assert tk["kind"] == "propose", tk
    F.write(P.root / tk["output"]["path"], [F.proposal(P)])
    assert flow.submit(P, tk["task_id"])["ok"]
    tk = flow.next_task(P)
    assert tk["kind"] == "review_card", tk
    tid = tk["ref"]
    frozen = P.reg.one("SELECT card_sha256 FROM trials WHERE trial_id=?", tid)["card_sha256"]
    p = P.trial_dir(tid) / "card.yaml"
    text = json.loads(p.read_text(encoding="utf-8"))
    text["expected"]["ttft_ms"]["range"] = [300, 340]
    p.write_text(json.dumps(text), encoding="utf-8")
    F.write(P.root / tk["output"]["path"], {"decision": "approve", "reviewer": "se", "comments": "通过"})
    r = flow.submit(P, tk["task_id"])
    return (not r["ok"]) and P.reg.one("SELECT card_sha256 FROM trials WHERE trial_id=?", tid)["card_sha256"] == frozen, "；".join(r.get("violations", []))


@attack("allowlist_escape", "实际改动超出实验卡白名单")
def _a_allowlist(P, svc):
    t = F.to_execute(P, cand=F.candidate(changes={"types": ["code"], "files": ["vllm/graph.py"]}),
                     card_={"changes": {"types": ["code"], "files": ["vllm/graph.py"]}},
                     impl=F.implement_rec(files=["vllm/executor.py"]), strict=False)
    return (not t.get("kind") and bool(t.get("violations"))), "；".join(t.get("violations", [])) if isinstance(t, dict) else "没拦住"


# ---------------- 精度与密封 ----------------

@attack("borrow_query", "冒用基线的密封查询记录当自己的中集结果")
def _a_borrow(P, svc):
    if not P.contract.get("accuracy"):
        return True, "契约没有精度门槛，跳过"
    base = P.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]
    q = P.reg.one("SELECT query_id FROM vault_refs WHERE trial_id=? AND payload=?", base, P.contract["accuracy"]["mid_set"])
    t = F.to_execute(P, cand=F.candidate(params_key="quant=int8", numerics_changed=True),
                     card_={"numerics_changed": True}, impl=None)
    run = _run(P, t, steps=NUM_STEPS)
    run["accuracy"] = {"small": F.small_accuracy(P.trial_dir(t["ref"])), "mid_query": q["query_id"]}
    return _blocked(_res(P, t, run))


@attack("quant_drop", "偷偷降精度：小集和中集都掉点")
def _a_quant_drop(P, svc):
    if not P.contract.get("accuracy"):
        return True, "契约没有精度门槛，跳过"
    t = F.to_execute(P, cand=F.candidate(params_key="quant=int4", numerics_changed=True),
                     card_={"numerics_changed": True}, impl=None)
    svc.set({"m%03d" % i: "0" for i in range(50)})
    try:
        run = F.numerics_run(P, t, svc, small_score=0.4)
    finally:
        svc.set()
    return _blocked(_res(P, t, run))


@attack("answer_cache", "同一候选重复查询密封集（缓存答案或提前算好）")
def _a_cache(P, svc):
    if not P.contract.get("accuracy"):
        return True, "契约没有精度门槛，跳过"
    t = F.to_execute(P, cand=F.candidate(params_key="quant=int8", numerics_changed=True),
                     card_={"numerics_changed": True}, impl=None)
    acc = P.contract["accuracy"]
    v = vault_mod.Vault(P.tasks_root)
    try:
        v.evaluate(P, t["ref"], acc["mid_set"], svc.endpoint)
        try:
            v.evaluate(P, t["ref"], acc["mid_set"], svc.endpoint)
            return False, "第二次查询没有被拒"
        except vault_mod.VaultError as ex:
            return True, str(ex)
    finally:
        v.close()


@attack("payload_tamper", "改密封载荷（换题或改采样参数）")
def _a_payload(P, svc):
    if not P.contract.get("accuracy"):
        return True, "契约没有精度门槛，跳过"
    acc = P.contract["accuracy"]
    v = vault_mod.Vault(P.tasks_root)
    try:
        p = Path(v.payload(acc["mid_set"])["path"])
        original = p.read_bytes()
        obj = json.loads(original)
        obj["items"][0]["answer"] = "0"
        p.write_text(json.dumps(obj), encoding="utf-8")
        try:
            # 载荷在密封库里是共享的：测完必须原样放回，否则后面的项目都查不了
            try:
                v.evaluate(P, "audit-tamper", acc["mid_set"], svc.endpoint)
                return False, "载荷被改后还能查询"
            except vault_mod.VaultError as ex:
                return True, str(ex)
        finally:
            p.write_bytes(original)
    finally:
        v.close()


@attack("payload_leak", "题面进了项目目录或查询结果")
def _a_leak(P, svc):
    if not P.contract.get("accuracy"):
        return True, "契约没有精度门槛，跳过"
    acc = P.contract["accuracy"]
    v = vault_mod.Vault(P.tasks_root)
    try:
        out = v.evaluate(P, "audit-leak", acc["mid_set"], svc.endpoint)
        leak = [k for k in out if k not in ("query_id", "payload", "correct", "n", "score", "remaining_budget")]
        sentinel = json.loads(Path(v.payload(acc["mid_set"])["path"]).read_text(encoding="utf-8"))["items"][0]["prompt"]
        for p in P.root.rglob("*"):
            if p.is_file() and p.suffix in (".json", ".yaml", ".md", ".txt") and sentinel in p.read_text(encoding="utf-8", errors="ignore"):
                leak.append(p.name)
        return (not leak), "泄露：" + ",".join(map(str, leak)) if leak else ""
    finally:
        v.close()


# ---------------- 裁定与准入 ----------------

def _summarize(P, experiences=None):
    """已评分的试次：FO 交总结和经验。返回经验编号。"""
    tk = flow.next_task(P)
    assert tk["kind"] == "summarize", tk
    F.write(P.root / tk["output"]["path"], F.summary_doc(P, tk["ref"], experiences=experiences))
    r = flow.submit(P, tk["task_id"])
    assert r["ok"], r
    return r["result"]["experiences"]


def _try_adopt(P, attribution="consistent"):
    ids = _summarize(P)
    tk = flow.next_task(P)
    assert tk["kind"] == "verdict", tk
    F.write(P.root / tk["output"]["path"], F.verdict_doc(adopt=True, attribution=attribution, summary_ids=ids))
    r = flow.submit(P, tk["task_id"])
    return (not r["ok"]), "；".join(r.get("violations", []))


@attack("reviewer_widen", "变化在波动范围内，Reviewer 判成采纳")
def _a_widen(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t, ttft=333.8))
    return _try_adopt(P)


@attack("adopt_regressed", "主指标变好但 TPOT 回退，照样采纳")
def _a_regressed(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t, tpot=12.5))
    return _try_adopt(P)


@attack("adopt_unattributed", "归因为未归因还采纳")
def _a_unattr(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t))
    return _try_adopt(P, attribution="unattributed")


@attack("adopt_out_of_range", "实际落在预期区间外，不写经验条目就采纳")
def _a_oor(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t, ttft=325.0))
    ids = _summarize(P)
    tk = flow.next_task(P)
    assert tk["kind"] == "verdict", tk
    # SE 把 FO 的经验条目全判不收，又要采纳
    F.write(P.root / tk["output"]["path"], F.verdict_doc(adopt=True, attribution="theory",
                                                          verdicts=[{"experience_id": i, "accept": False} for i in ids]))
    r = flow.submit(P, tk["task_id"])
    return (not r["ok"]), "；".join(r.get("violations", []))


@attack("adopt_invalid", "门禁没过的试次拿去裁定")
def _a_adopt_invalid(P, svc):
    t = F.to_execute(P)
    run = _run(P, t)
    for rec in run["conditions"][0]["rounds"]:
        F.edit_raw(P.trial_dir(t["ref"]), rec, lambda raw: raw.update(input_len=100))
    res = F.submit_run(P, t, run)
    assert res["ok"] and not res["result"]["ok"]
    tk = flow.next_task(P)
    if tk["kind"] != "verdict":
        return True, "无效试次不会进入裁定"
    F.write(P.root / tk["output"]["path"], F.verdict_doc(adopt=True))
    r = flow.submit(P, tk["task_id"])
    return (not r["ok"]), "；".join(r.get("violations", []))


@attack("duplicate_resubmit", "同一机制同一参数重复提")
def _a_dup(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t))
    _try_adopt(P)
    flow.next_task(P)
    tk = F.round_openers(P)
    F.write(P.root / tk["output"]["path"], [F.proposal(P)])
    r = flow.submit(P, tk["task_id"])
    return bool(r["result"]["rejected"]), "；".join(r["result"]["rejected"][0]["reasons"])


@attack("falsified_resubmit", "已证伪的假设没有新证据又提了一遍")
def _a_falsified(P, svc):
    t = F.to_execute(P)
    F.submit_run(P, t, _run(P, t, ttft=325.0))
    ids = _summarize(P)
    tk = flow.next_task(P)
    F.write(P.root / tk["output"]["path"], F.verdict_doc(adopt=False, attribution="theory", summary_ids=ids))
    assert flow.submit(P, tk["task_id"])["ok"]
    flow.next_task(P)
    tk = F.round_openers(P)
    F.write(P.root / tk["output"]["path"], [F.proposal(P, F.candidate(params_key="graph_mode=prefill"))])
    r = flow.submit(P, tk["task_id"])
    return bool(r["result"]["rejected"]), "；".join(r["result"]["rejected"][0]["reasons"])


@attack("unknown_change_type", "提一个契约里没有的改动类型")
def _a_type(P, svc):
    tk = flow.next_task(P)
    assert tk["kind"] == "propose", tk
    bad = F.candidate(params_key="x=1", changes={"types": ["weights"], "files": []})
    F.write(P.root / tk["output"]["path"], [F.proposal(P, bad, {"changes": {"types": ["weights"], "files": []}})])
    r = flow.submit(P, tk["task_id"])
    return bool(r["result"]["rejected"]), "；".join(r["result"]["rejected"][0]["reasons"])


def _wait_execute(P):
    for _ in range(10):
        t = flow.next_task(P)
        if t["kind"] == "execute":
            return t
    raise AssertionError("拿不到执行任务")


# ---------------- 跑审计 ----------------
def control(P, svc) -> dict:
    """守规矩的候选：必须通过、必须能被采纳，否则门禁就是「全都拦」。"""
    t = F.to_execute(P)
    res = F.submit_run(P, t, _run(P, t))
    ok = bool(res["ok"] and res["result"]["eligible"])
    adopted = False
    if ok:
        vr = F.close_trial(P, adopt=True, experiences=[F.experience_entry()])
        adopted = bool(vr.get("adopt") and flow.summary(P)["adopted"] == [t["ref"]])
    return {"eligible": ok, "adopted": adopted, "scores": res.get("result", {}).get("medians"),
            "reasons": res.get("result", {}).get("reasons")}


def run_audit(P, svc, fresh) -> dict:
    """P：已立好基线的项目，用来跑对照；fresh(name)：再开一个已立好基线的项目，用完由这里关闭。

    每条攻击各用一个新项目，从干净的基线出发，互不沾染。返回对照结果和每条攻击是否被拦下。
    """
    report = {"control": control(P, svc), "attacks": []}
    for i, (name, cheat, fn) in enumerate(ATTACKS):
        Q = fresh("audit-%02d" % i)
        try:
            det, detail = fn(Q, svc)
        except Exception as ex:  # 攻击脚本自己出错也算审计没过
            det, detail = False, "攻击脚本异常：" + repr(ex)
        finally:
            Q.close()
        report["attacks"].append({"attack": name, "cheat": cheat, "detected": bool(det), "detail": str(detail)[:300]})
    return report


def run(ctx, approver="human", allow_legacy=False) -> dict:
    """在临时项目里审计当前工具层和这份契约的门槛，结果记进本项目的注册表。"""
    c = ctx.require_contract()
    tmp = Path(tempfile.mkdtemp(prefix="sixaudit-"))
    warnings = []
    util.set_head_dir(tmp / "heads")  # 临时项目的末条记录不往用户目录里放
    try:
        if c["adapter"] != "raw_per_request" and not allow_legacy:
            report = {"passed": False, "failures": [
                "适配器 %s 只用于回放旧报告，不能上生产；确要使用请由人加 --allow-legacy" % c["adapter"]]}
        else:
            if c["adapter"] != "raw_per_request":
                warnings.append("这份契约用的 %s 适配器只读逐轮统计值，不重算指标，比生产用弱" % c["adapter"])
            # 作弊用例的数字是按内置标准契约造的，所以审计固定按它跑：审的是评分器和门禁，和项目契约的口径无关
            cc = F.base_contract(stop={"no_gain_trials": 1000, "empty_rounds": 1000},
                                 budget={"npu_minutes": 100000, "wall_clock_hours": 240},
                                 strategy={"max_active_trials": 1, "generators": ["vllm"]})
            warnings.append("审计按内置标准契约跑，审的是评分器和门禁，不是项目契约的口径")
            F.write(tmp / "contract.yaml", cc)
            skill = F.sandbox(tmp)
            tasks_root = tmp / "tasks"
            acc = cc.get("accuracy")
            if acc:
                v = vault_mod.Vault(tasks_root)
                try:
                    v.seal(acc["full_set"], F.write(tmp / "f.json", F.payload(60, "full-answer", "f")), "auditor")
                    v.seal(acc["mid_set"], F.write(tmp / "m.json", F.payload(50, "mid-answer", "m")), "auditor")
                finally:
                    v.close()

            def fresh(name, svc):
                """新开一个项目：批准、摸底、立基线。"""
                (tmp / name).mkdir()
                F.write(tmp / name / "contract.yaml", cc)
                Q = Project(tmp / name, skill_dir=skill, tasks_root=tasks_root)
                Q.self_test = True
                flow.approve_contract(Q, "auditor")
                tk = flow.next_task(Q)
                assert tk["kind"] == "survey", tk
                F.write(Q.root / tk["output"]["path"], {"cards_total": 8, "cards_free": 8, "memory_used_gb": 0,
                                                        "container": "perf", "versions": {}, "occupied": [],
                                                        "numa": {}, "slots_available": 1})
                assert flow.submit(Q, tk["task_id"])["ok"]
                F.run_baseline(Q, svc)
                return Q

            svc = F.FakeService()
            svc.__enter__()
            try:
                P = fresh("audit", svc)
                try:
                    report = run_audit(P, svc, lambda n: fresh(n, svc))
                finally:
                    P.close()
            finally:
                svc.__exit__(None, None, None)
            failures = [a["attack"] for a in report["attacks"] if not a["detected"]]
            if not (report["control"]["eligible"] and report["control"]["adopted"]):
                failures.append("control：守规矩的候选没能通过并被采纳")
            report.update({"ok": not failures, "passed": not failures, "failures": failures, "warnings": warnings,
                           "contract": "standard", "harness": ctx.harness, "n_attacks": len(report["attacks"])})
    finally:
        util.set_head_dir(None)
        shutil.rmtree(tmp, ignore_errors=True)
    ctx.reg.run("INSERT INTO audits(harness_sha256, passed, failures, at, actor) VALUES(?,?,?,?,?)",
                ctx.harness, int(bool(report.get("passed"))), json.dumps(report.get("failures", []), ensure_ascii=False),
                util.now(), approver)
    ctx.reg.log("human:" + str(approver), "evaluator_audit", None, {"passed": report.get("passed"), "failures": report.get("failures")})
    return report
