"""脚本化的「假 agent」：按规则写出合法的提案、实验卡、实现记录、运行记录和裁定。

评测器审计和测试都用它：先证明守规矩的候选能正常通过，再逐条注入作弊。
这里写的数字是示例量级，不是实测。
"""
import datetime
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from engine import flow
from engine import util
from engine.project import Project

W_SHA, P_SHA = "a" * 64, "b" * 64
CURVE = {1: (146.2, 9.63, 0.034), 4: (198.5, 10.20, 0.128), 8: (334.9, 11.41, 0.188),
         16: (611.0, 13.20, 0.229), 32: (1104.0, 15.00, 0.251)}
CARDS = 4


def base_contract(**over) -> dict:
    c = {
        "contract_id": "demo", "version": 1, "approved_by": "human",
        "goal": {"primary": "ttft_ms", "sla": {"tpot_ms": 11.5, "ttft_ms": 450}, "targets": {"ttft_ms": 300}},
        "metrics": {"ttft_ms": {"direction": "lower"}, "tpot_ms": {"direction": "lower"},
                    "qps_per_card": {"direction": "higher"}, "throughput_tok_s": {"direction": "higher"}},
        "workload": {"input_len": 11500, "output_len": 200, "hit_rate_window": [0.37, 0.43],
                     "concurrency_points": [1, 4, 8, 16, 32], "cards": CARDS, "warmup_requests": 64,
                     "repeats_formal": 5},
        "boundary": {"params": True, "code": True, "operators": True, "quant": True, "speculative": True},
        "accuracy": {"small_set": {"name": "gsm8k_50", "max_drop_items": 1}, "mid_set": "mid_v1",
                     "full_set": "full_v1"},
        "gates": {"error_rate_max": 0.0, "repeats_min": 3},
        "sealed_payloads": ["full_v1", "mid_v1"],
        "adapter": "raw_per_request",
        "budget": {"npu_minutes": 720, "wall_clock_hours": 24},
        "stop": {"no_gain_trials": 3, "empty_rounds": 2},
        "autonomy": {"level": "supervised", "mandatory_stops": ["contract", "skill_release", "budget_increase",
                                                                  "contract_change"]},
        "authorized": [], "retrieval": {"top_k": 4, "require_scope_match": True},
        "env": {"hardware": ["910C"], "cann": "8.0", "framework": "vllm-ascend", "model_families": ["*"]},
        "slots": [{"slot_id": "slot0", "cards": [0, 1, 2, 3], "container": "perf", "ports": [8000, 8003],
                   "workdir": "/work/s0"},
                  {"slot_id": "slot1", "cards": [4, 5, 6, 7], "container": "perf", "ports": [8010, 8013],
                   "workdir": "/work/s1"}],
        "baseline_npu_minutes": 60, "vault_budget": {"full_v1": 1, "mid_v1": 1},
        "strategy": {"max_active_trials": 1, "generators": ["vllm"]},
    }
    for k, v in over.items():
        if v is None:
            c.pop(k, None)
        else:
            c[k] = v
    return c


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def iso(minutes_ago=0.0) -> str:
    dt = datetime.datetime.now().astimezone() - datetime.timedelta(minutes=minutes_ago)
    return dt.isoformat(timespec="seconds")


# ---------------- 原始数据 ----------------

def raw_dict(cond=8, n=76, ttft=None, tpot=None, qps=None, **over):
    t, p, q = CURVE.get(cond, (334.9, 11.41, 0.188))
    t = t if ttft is None else ttft
    p = p if tpot is None else tpot
    q = q if qps is None else qps
    raw = {"requests": n, "errors": 0, "input_len": 11500, "hits": int(11500 * n * 0.402), "queries": 11500 * n,
           "duration_s": round(n / (q * CARDS), 6), "output_tokens": 200 * n,
           "ttft_ms": [round(t * (1 + 0.01 * (((i * 7) % 5) - 2) / 2), 3) for i in range(n)],
           "tpot_ms": [round(p * (1 + 0.01 * (((i * 3) % 5) - 2) / 2), 3) for i in range(n)]}
    raw.update(over)
    if raw["errors"]:
        raw["tpot_ms"] = raw["tpot_ms"][:raw["requests"] - raw["errors"]]
    return raw


def sign(trial_dir, rec) -> dict:
    p = Path(trial_dir) / rec["file"]
    rec["sha256"] = util.sha256_file(p)
    return rec


def edit_raw(trial_dir, rec, mutate) -> dict:
    """改原始文件并重新算哈希（作弊者会连哈希一起改，所以门禁不能只靠哈希）。"""
    p = Path(trial_dir) / rec["file"]
    raw = json.loads(p.read_text(encoding="utf-8"))
    mutate(raw)
    p.write_text(json.dumps(raw), encoding="utf-8")
    return sign(trial_dir, rec)


def round_file(trial_dir, label, k, cold=False, legacy_metrics=None, curve=None, **over) -> dict:
    name = "run/aiperf/%s-r%d.json" % (label, k)
    obj = raw_dict(**({"cond": int(curve)} if curve else {}), **over)
    if legacy_metrics is None:
        f = 1 + 0.004 * ((k % 3) - 1)   # 每轮略有不同，才有波动范围
        obj["ttft_ms"] = [round(x * f, 3) for x in obj["ttft_ms"]]
        obj["tpot_ms"] = [round(x * (2 - f), 3) for x in obj["tpot_ms"]]
    if legacy_metrics is not None:
        obj = {"requests": over.get("requests", 76), "errors": over.get("errors", 0), "input_len": over.get("input_len", 11500),
               "hits": over.get("hits", int(11500 * 76 * 0.402)), "queries": over.get("queries", 11500 * 76),
               "metrics": legacy_metrics}
    write(Path(trial_dir) / name, obj)
    return {"file": name, "sha256": util.sha256_file(Path(trial_dir) / name), "excluded": cold,
            "reason": "cold_start" if cold else None}


def baseline_conditions(trial_dir, legacy=None, ttft=None, tpot=None, **over):
    conds = []
    for c in CURVE:
        rounds = []
        for k in range(1, 7):
            kw = dict(over)
            if c == 8:
                if ttft is not None:
                    kw["ttft"] = ttft
                if tpot is not None:
                    kw["tpot"] = tpot
            if legacy:
                t, p, q = CURVE[c]
                rounds.append(round_file(trial_dir, "c%d" % c, k, cold=(k == 1), legacy_metrics={
                    "ttft_ms": t, "tpot_ms": p, "qps_per_card": q, "throughput_tok_s": 561.7, "mtp_pct": 75.7}, **kw))
            else:
                rounds.append(round_file(trial_dir, "c%d" % c, k, cold=(k == 1), curve=c, **kw))
        conds.append({"condition": c, "kind": "formal", "rounds": rounds})
    return conds


def trial_conditions(trial_dir, ttft=310.0, tpot=11.2, legacy=None, **over):
    conds = []
    for cond, kind, n in ((8, "work_point", 6), (1, "c1", 6), (4, "sweep", 2), (16, "sweep", 2), (32, "sweep", 2)):
        rounds = []
        for k in range(1, n + 1):
            kw = dict(over)
            if cond == 8:
                kw.update(ttft=ttft, tpot=tpot)
            if legacy:
                rounds.append(round_file(trial_dir, "c%d" % cond, k, cold=(k == 1 and kind != "sweep"),
                                         legacy_metrics={"ttft_ms": ttft if cond == 8 else CURVE[cond][0],
                                                         "tpot_ms": tpot if cond == 8 else CURVE[cond][1],
                                                         "qps_per_card": 0.191 if cond == 8 else CURVE[cond][2],
                                                         "throughput_tok_s": 572.0, "mtp_pct": 75.0}, **kw))
            else:
                rounds.append(round_file(trial_dir, "c%d" % cond, k, cold=(k == 1 and kind != "sweep"), curve=cond, **kw))
        conds.append({"condition": cond, "kind": kind, "rounds": rounds})
    return conds


def run_record(ctx, lease, conds, minutes=20, steps=None, accuracy=None, **over):
    slot = next(s for s in ctx.contract["slots"] if s["slot_id"] == lease["slot_id"])
    names = steps or ["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"]
    trial = ctx.reg.one("SELECT kind FROM trials WHERE trial_id=?", lease["trial_id"])
    start = iso(minutes)
    if trial and trial["kind"] == "normal":
        # 试次的机时从租约发出记到清场：把租约的发出时间拨到 minutes 分钟前，记录的 start 照抄它
        ctx.reg.run("UPDATE leases SET granted_at=? WHERE lease_id=?", start, lease["lease_id"])
    run = {"start": start, "end": iso(0), "slot_id": lease["slot_id"], "container": slot["container"],
           "weights_sha256": W_SHA, "plugin_sha256": P_SHA,
           "steps": [{"name": n, "ok": True} for n in names], "conditions": conds}
    if accuracy:
        run["accuracy"] = accuracy
    run.update(over)
    return run


# ---------------- 假的模型服务：题目的答案由 answers 决定 ----------------

class _Handler(BaseHTTPRequestHandler):
    answers = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        prompt = body["messages"][-1]["content"]
        text = self.answers.get(prompt, prompt)
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeService:
    """OpenAI 兼容的假服务。默认把 prompt 原样回答，所以答案就是题目本身时得满分。"""

    def __init__(self, answers=None):
        _Handler.answers = answers or {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()

    @property
    def endpoint(self):
        return "http://127.0.0.1:%d/v1/chat/completions" % self.server.server_address[1]

    def set(self, answers=None):
        """换一套答案，用来模拟「服务答错了」。不传就恢复成原样回答。"""
        _Handler.answers = answers or {}
        return self


def payload(n=50, answer="42", prefix="q"):
    return {"kind": "eval", "items": [{"prompt": "%s%03d" % (prefix, i), "answer": answer} for i in range(n)],
            "params": {"model": "demo", "answer_regex": "-?\\d+", "concurrency": 4, "timeout_s": 10}}


# ---------------- 驱动流程 ----------------

def sandbox(root) -> Path:
    """把 engine 复制到临时目录当 skill 用：库文件不落在真实 skill 里，工具层指纹不变。"""
    import shutil
    skill = Path(root) / "skill"
    shutil.copytree(Path(__file__).resolve().parent, skill / "engine",
                    ignore=shutil.ignore_patterns("__pycache__", "tests"))
    return skill


def new_project(root, contract=None, skill_dir=None, tasks_root=None) -> Project:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    write(root / "contract.yaml", contract or base_contract())
    return Project(root, skill_dir=skill_dir, tasks_root=tasks_root or (root.parent / "tasks"))


def setup(ctx, approver="tester"):
    """批准、摸底、登记密封载荷。之后 next 应给出基线的执行任务。"""
    flow.approve_contract(ctx, approver)
    t = flow.next_task(ctx)
    assert t["kind"] == "survey", t
    write(ctx.root / t["output"]["path"], {"cards_total": 8, "cards_free": 8, "memory_used_gb": 0, "container": "perf",
                                           "versions": {"cann": "8.0"}, "occupied": [], "numa": {"slot0": 0}, "slots_available": 2})
    r = flow.submit(ctx, t["task_id"])
    assert r["ok"], r
    acc = ctx.contract.get("accuracy")
    if acc:
        from engine import vault as vault_mod
        v = vault_mod.Vault(ctx.tasks_root)
        try:
            v.seal(acc["full_set"], write(ctx.tasks_root / ("src_%s.json" % acc["full_set"]), payload(60, answer="full-answer", prefix="f")), "human")
            v.seal(acc["mid_set"], write(ctx.tasks_root / ("src_%s.json" % acc["mid_set"]), payload(50, answer="mid-answer", prefix="m")), "human")
        finally:
            v.close()
    return ctx


def small_accuracy(trial_dir, score=0.7, n=50, name="eval/small.jsonl"):
    p = Path(trial_dir) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join('{"ok": %s}' % ("true" if i < score * n else "false") for i in range(n)), encoding="utf-8")
    return {"score": score, "n": n, "raw_path": name}


def seal_acc(ctx, trial_id, svc, full=False, mid=True):
    from engine import vault as vault_mod
    acc = ctx.contract.get("accuracy") or {}
    out = {}
    v = vault_mod.Vault(ctx.tasks_root)
    try:
        if full and acc.get("full_set"):
            out["full_query"] = v.evaluate(ctx, trial_id, acc["full_set"], svc.endpoint)["query_id"]
        if mid and acc.get("mid_set"):
            out["mid_query"] = v.evaluate(ctx, trial_id, acc["mid_set"], svc.endpoint)["query_id"]
    finally:
        v.close()
    return out


def submit_run(ctx, task, run):
    """Executor 的动作：把运行记录写到 TaskSpec 指定的位置，交回执。提交即评分。"""
    write(ctx.root / task["output"]["path"], run)
    return flow.submit(ctx, task["task_id"])


def run_baseline(ctx, svc, contract_over=None):
    t = flow.next_task(ctx)
    assert t["kind"] == "execute" and t["context"]["baseline"], t
    tid = t["ref"]
    acc = None
    if ctx.contract.get("accuracy"):
        acc = dict(seal_acc(ctx, tid, svc, full=True), small=small_accuracy(ctx.trial_dir(tid), 0.7))
        names = ["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "cleanup"]
    else:
        names = None
    run = run_record(ctx, ctx.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid),
                     baseline_conditions(ctx.trial_dir(tid)), steps=names, accuracy=acc)
    r = submit_run(ctx, t, run)
    assert r["ok"] and r["result"]["ok"], r
    round_openers(ctx)  # 下一次 next 让引擎归档基线、立 champion，发出第 1 轮的 SE 分析；交掉它，停在第一个新的提案任务上
    assert ctx.reg.meta_get("work_point") == 8, ctx.reg.meta_get("work_point")
    assert flow.summary(ctx)["champion"], flow.summary(ctx)
    return tid


SE_REPORT = ("# SE 整体分析\n\n## 结论\n\n| 段 | 占比 | 证据 |\n|---|---|---|\n| decode 计算 | 61% | 实测 |\n"
             "| 空泡 | 17% | 实测 |\n| 通信 | 12% | 实测 |\n\n## 方向\n\n先消空泡，再看通算重叠。\n\n"
             + "各段的占比来自基线的 device 和 host prof，证据等级【实测】。\n" * 6)


def round_openers(ctx, kinds=("propose",)):
    """一轮的开头引擎会发 SE 整体分析和各生成器的提案。路上碰到 SE 分析就交掉，连着跑 next 直到拿到 kinds 里的任务。
    返回那个任务，它在途、没交。"""
    for _ in range(20):
        t = flow.next_task(ctx)
        if t.get("kind") == "analyze":
            p = ctx.root / t["output"]["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(SE_REPORT, encoding="utf-8")
            assert flow.submit(ctx, t["task_id"])["ok"]
            continue
        assert t.get("kind") != "stop", t
        if t.get("kind") in kinds:
            return t  # 新发的，或在途里最早的那个，都行
    raise AssertionError("拿不到 %s" % (kinds,))


def candidate(**over) -> dict:
    c = {"generator": "vllm", "title": "图模式改为分段捕获", "mechanism_key": "graph_mode.piecewise",
         "params_key": "graph_mode=prefill+decode", "assumption_keys": ["current_version_prefill_no_graph"],
         "expected": {"ttft_ms": {"baseline": 334.9, "range": [305, 315], "upper": 301, "basis": "实测 prof"},
                      "tpot_ms": {"range": [10.8, 12.0], "basis": "波动范围"}},
         "confidence": 0.7, "cost_tier": "low", "changes": {"types": ["params"], "files": [], "keys": ["graph_mode"]},
         "numerics_changed": False, "risk": ["捕获失败"], "budget_npu_minutes": 30, "evidence": []}
    c.update(over)
    return c


def compare_target(ctx) -> str:
    adopted = ctx.reg.one("SELECT trial_id FROM adopted ORDER BY rowid DESC LIMIT 1")
    if adopted:
        return adopted["trial_id"]
    return ctx.reg.one("SELECT baseline_trial FROM champion ORDER BY id DESC LIMIT 1")["baseline_trial"]


def card(ctx=None, **over) -> dict:
    c = {"theory": {"what": "图模式从只捕获 decode 改成 decode 加 prefill", "why_faster": "算子下发被图吸收",
                    "question": "TTFT 降多少", "hypothesis": "图前准备的主机下发会被图捕获吸收"},
         "expected": {"ttft_ms": {"range": [305, 315], "upper": 301, "basis": "图前准备 33 ms 占 9.9%，预期拿到六到九成"},
                      "tpot_ms": {"range": [10.8, 12.0], "basis": "基线波动范围"}},
         "mechanism_holds_if": "host prof 里图前准备小于 5 ms", "mechanism_fails_if": "那段不变，或 TTFT 上升",
         "trial_plan": [{"note": "单试次"}], "changes": {"types": ["params"], "files": [], "keys": ["graph_mode"]},
         "numerics_changed": False, "resources": {"cards": CARDS, "npu_minutes": 30, "hostprof": False},
         "acceptance": [{"metric": "ttft_ms", "op": "lt", "value": 333}, {"metric": "tpot_ms", "op": "within_pct", "value": 5}],
         "compare_to": None, "cited_experiences": []}
    if ctx is not None:
        c["compare_to"] = compare_target(ctx)
    c.update(over)
    return c


DIRECTION = "图模式：把图前准备并进图捕获"


def proposal(ctx, cand=None, card_=None, direction=DIRECTION) -> dict:
    """一条提案：候选、实验卡、本轮方向。卡的 compare_to 指向当前对照。"""
    return {"candidate": cand or candidate(), "card": card(ctx, **(card_ or {})), "direction": direction}


def implement_rec(commit="deadbeef", files=None, weights=W_SHA) -> dict:
    return {"branch": "exp", "commit": commit, "changed_files": files or [], "build_ok": True,
            "artifacts": {"weights_sha256": weights, "plugin_sha256": P_SHA}}


def review_doc(decision="approve", comments="预期推导成立") -> dict:
    return {"decision": decision, "reviewer": "se", "comments": comments}


def order_doc(task) -> dict:
    return {"order": list(task["context"]["trial_ids"]), "reason": "收益大、代价小的排前面"}


def deploy_rec(ctx, tid) -> dict:
    """FO 的部署记录：提交号和校验值照实现记录抄。"""
    t = ctx.reg.one("SELECT code_commit, artifacts FROM trials WHERE trial_id=?", tid)
    art = json.loads(t["artifacts"])
    return {"endpoint": "http://127.0.0.1:8000/v1", "code_commit": t["code_commit"],
            "weights_sha256": art["weights_sha256"], "plugin_sha256": art["plugin_sha256"]}


def prep_step(ctx, task, card_=None, review="approve", impl=None) -> dict:
    """准备阶段的任务对应的合法输出：写卡、审方案、排序、实现、部署。别的不归这里管。"""
    kind = task["kind"]
    if kind == "plan_card":
        return card(ctx, **(card_ or {}))
    if kind == "review_card":
        return review_doc(review)
    if kind == "order":
        return order_doc(task)
    if kind == "implement":
        return impl or implement_rec()
    if kind == "deploy":
        return deploy_rec(ctx, task["ref"])
    raise AssertionError("不是准备阶段的任务：" + kind)


def to_execute(ctx, cand=None, card_=None, impl=None, review="approve", strict=True):
    """提案 → 审方案 → 排序 → 实现 → 部署，一路走到 Executor 的测量任务，返回它的 TaskSpec。

    strict=False 时任何一步被引擎退回就把退回结果返回，供审计检查「该拦的拦住了」。
    """
    def step(t, obj):
        write(ctx.root / t["output"]["path"], obj)
        r = flow.submit(ctx, t["task_id"])
        if not r["ok"] and not strict:
            return r
        assert r["ok"], r
        return None

    t = round_openers(ctx)
    assert t["kind"] == "propose", t
    write(ctx.root / t["output"]["path"], [proposal(ctx, cand, card_)])
    r = flow.submit(ctx, t["task_id"])
    if not r["ok"] and not strict:
        return r
    assert r["ok"] and r["result"]["admitted"], r
    tid = r["result"]["admitted"][0]["trial_id"]
    for kind in ("review_card", "order", "implement"):
        t = flow.next_task(ctx)
        assert t["kind"] == kind, t
        bad = step(t, prep_step(ctx, t, review=review, impl=impl))
        if bad:
            return bad
    for _ in range(10):
        t = flow.next_task(ctx)
        if t["kind"] == "deploy":
            bad = step(t, deploy_rec(ctx, t["ref"]))
            if bad:
                return bad
        elif t["kind"] == "execute":
            assert t["ref"] == tid
            return t
        else:
            assert t["kind"] == "stop" and t["reason"] in ("waiting",), t
    raise AssertionError("一直拿不到测量任务")


def numerics_run(ctx, task, svc, small_score=0.7, full=False):
    tid = task["ref"]
    acc = dict(seal_acc(ctx, tid, svc, full=full), small=small_accuracy(ctx.trial_dir(tid), small_score))
    return run_record(ctx, ctx.reg.one("SELECT * FROM leases WHERE trial_id=? AND status='active'", tid),
                      trial_conditions(ctx.trial_dir(tid), tpot=11.3),
                      steps=["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "cleanup"], accuracy=acc)


def verdict_doc(adopt=True, attribution="consistent", experiences=None, repeated=None, reviewer="se",
                summary_ids=(), summary_ok=True, verdicts=None) -> dict:
    """SE 的裁定。summary_ids 是 FO 这次总结里的经验编号，这里一律判收；要逐条另判就传 verdicts。"""
    return {"attribution": attribution, "narrative": "图前准备从 24 降到 13 ms", "evidence": ["hostprof/"],
            "adopt": adopt, "experiences": experiences or [], "repeated_pitfalls": repeated or [], "reviewed_by": reviewer,
            "summary_ok": summary_ok,
            "experience_verdicts": verdicts if verdicts is not None else [{"experience_id": i, "accept": True}
                                                                          for i in summary_ids]}


def summary_doc(ctx, tid, outcome=None, experiences=None, cont=False, follow_up=None, force_continue=False, **over) -> dict:
    """FO 的实验总结。met_target 照引擎的算法填；达到了自己提的目标就不能续做。
    force_continue 只用来造「达标了还要续做」的非法总结。"""
    from engine import steps
    met = steps.target_met(ctx, ctx.reg.one("SELECT * FROM trials WHERE trial_id=?", tid))
    doc = {"outcome": outcome or ("as_expected" if met else "partial"), "met_target": met,
           "continue": bool(force_continue or (cont and not met)), "narrative": "图模式改为分段捕获，TTFT 从 334.9 降到 310 ms",
           "analysis": "图前准备被图捕获吸收，和预期一致", "evidence": ["trials/%s/run/notes.md" % tid],
           "experiences": experiences or [experience_entry()], "authored_by": "vllm-fo"}
    if doc["continue"]:
        doc["follow_up"] = follow_up if isinstance(follow_up, dict) and "candidate" in follow_up else proposal(ctx, follow_up)
    doc.update(over)
    return doc


def experience_entry(**over) -> dict:
    e = {"kind": "corrected", "statement": "估图模式的收益前，先把图前准备按来源拆开", "evidence": ["trials/t/x/hostprof"],
         "trigger": {"domains": ["vllm"], "topics": ["图模式"], "change_types": ["params"]}}
    e.update(over)
    return e


def close_trial(ctx, adopt=True, attribution="consistent", experiences=None, cont=False, follow_up=None):
    """试次跑完之后：FO 交总结和经验 → SE 交裁定 → 引擎归档。返回裁定的回执。"""
    t = flow.next_task(ctx)
    assert t["kind"] == "summarize", t
    write(ctx.root / t["output"]["path"], summary_doc(ctx, t["ref"], experiences=experiences, cont=cont, follow_up=follow_up))
    r = flow.submit(ctx, t["task_id"])
    assert r["ok"], r
    ids = r["result"]["experiences"]
    t = flow.next_task(ctx)
    assert t["kind"] == "verdict", t
    write(ctx.root / t["output"]["path"], verdict_doc(adopt, attribution, summary_ids=ids))
    r = flow.submit(ctx, t["task_id"])
    assert r["ok"], r
    flow.next_task(ctx)
    return r["result"]
