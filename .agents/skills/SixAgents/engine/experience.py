"""经验库。每条经验是结构化记录：什么时候用、在哪些条件下成立、证据是什么、被引用后结果如何。

项目作用域的条目在项目注册表里（x 开头），跨项目的在 skill 的 experience/library.db（L 开头）。
检索按触发条件和作用域匹配，未审的条目不入检索。前提被推翻时，依赖它的条目标为待复核。
"""
import re

from engine import state
from engine import util
from engine.registry import jdump, jload

KINDS = ("pitfall", "practice", "corrected", "checkpoint")


def _reg_for(ctx, exp_id):
    return ctx.library() if str(exp_id).startswith("L") else ctx.reg


def exists(ctx, exp_id) -> bool:
    reg = _reg_for(ctx, exp_id)
    try:
        return bool(reg.one("SELECT 1 FROM experiences WHERE experience_id=?", exp_id))
    finally:
        if reg is not ctx.reg:
            reg.close()


def default_scope(ctx) -> dict:
    env = ctx.contract.get("env") or {}
    return {"model_families": env.get("model_families", ["*"]), "hardware": env.get("hardware", ["*"]),
            "cann": env.get("cann", "*"), "framework": env.get("framework", "*")}


def _ver_ok(constraint, value) -> bool:
    """作用域里的版本条件，例如 ">= 8.0"、"910C"、"*"。"""
    if constraint in (None, "*", "") or value in (None, "", "*"):
        return True
    m = re.match(r"^\s*(>=|<=|>|<|=)?\s*(.+?)\s*$", str(constraint))
    op, ver = m.group(1) or "=", m.group(2)

    def tup(s):
        out = []
        for part in re.split(r"[.\-]", str(s)):
            out.append(int(part) if part.isdigit() else part)
        return tuple(out)
    try:
        a, b = tup(value), tup(ver)
        return {"=": a == b, ">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b}[op]
    except (TypeError, ValueError):
        return str(value) == str(ver)


def _compatible(k, want, have) -> bool:
    """条目作用域里的一个条件和查询值是否相容。"""
    if k == "cann":
        return _ver_ok(want, have)
    if isinstance(want, list) and isinstance(have, list):
        return "*" in want or bool(set(want) & set(have))
    if isinstance(want, list):
        return "*" in want or have in want
    if isinstance(have, list):
        return "*" in have or want in have
    return str(want) == str(have)


def scope_matches(entry_scope, query_scope, require=True) -> bool:
    """条目的每个作用域键都要和查询条件相容。"*" 表示不限。

    require 是契约的 require_scope_match：为真时任何对不上都排除；为假时对不上也放行（契约放宽了作用域要求）。
    """
    for k, want in (entry_scope or {}).items():
        if want in ("*", None):
            continue
        have = (query_scope or {}).get(k)
        if have in (None, "", "*"):
            if require:
                return False
            continue
        if require and not _compatible(k, want, have):
            return False
    return True


def trigger_matches(trigger, domains) -> bool:
    ds = (trigger or {}).get("domains") or ["*"]
    return "*" in ds or "*" in (domains or []) or bool(set(ds) & set(domains or []))


def entry_errors(entry) -> list:
    e = []
    if not isinstance(entry, dict):
        return ["经验条目不是映射"]
    if entry.get("kind") not in KINDS:
        e.append("kind 只能是 " + "、".join(KINDS))
    if not isinstance(entry.get("statement"), str) or not entry["statement"].strip():
        e.append("statement 要写清一句话的结论")
    ev = entry.get("evidence")
    if not (isinstance(ev, list) and ev and all(isinstance(x, str) and x.strip() for x in ev)):
        e.append("evidence 要是非空的证据列表")
    return e


def insert_entry(ctx, entry, status, origin, reviewed_by=None, reg=None, prefix="x") -> str:
    """入库。status: pending 或 valid（Reviewer 写的条目直接 valid）。"""
    reg = reg or ctx.reg
    eid = entry.get("experience_id") or reg.next_id(prefix)
    entry["experience_id"] = eid
    dep = entry.get("depends_on") or []
    if not isinstance(dep, list):
        dep = []
    reg.run("INSERT INTO experiences(experience_id, kind, statement, trigger, scope, evidence, status, supersedes,"
            " depends_on, stats, origin, created_at, reviewed_by, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            eid, entry.get("kind"), entry.get("statement"), jdump(entry.get("trigger")), jdump(entry.get("scope")),
            jdump(entry.get("evidence")), status, entry.get("supersedes"), jdump(dep), jdump({}),
            jdump(origin), util.now(), reviewed_by, entry.get("note"))
    return eid


def record_retrieved(ctx, ids):
    for eid in ids:
        reg = _reg_for(ctx, eid)
        try:
            row = reg.one("SELECT stats FROM experiences WHERE experience_id=?", eid)
            if row:
                st = jload(row["stats"]) or {}
                st["retrieved"] = st.get("retrieved", 0) + 1
                reg.run("UPDATE experiences SET stats=? WHERE experience_id=?", jdump(st), eid)
        finally:
            if reg is not ctx.reg:
                reg.close()


def _rank_of(row, domains) -> tuple:
    st = jload(row["stats"]) or {}
    cited, pos = st.get("cited", 0), st.get("positive", 0)
    return (int(trigger_matches(jload(row["trigger"]), domains) and (jload(row["trigger"]) or {}).get("domains") != ["*"]),
            (pos / cited) if cited else 0.5, cited, st.get("retrieved", 0))


def retrieve(ctx, domains, top_k=8, scope=None) -> list:
    """按触发条件和作用域检索，返回带来源的条目，最多 top_k 条。"""
    c = ctx.contract
    scope = scope if scope is not None else default_scope(ctx)
    rows, lib = [], ctx.library()
    try:
        for r in ctx.reg.all("SELECT * FROM experiences WHERE status='valid'"):
            rows.append((r, "project", ctx.reg))
        for r in lib.all("SELECT * FROM experiences WHERE status='valid'"):
            rows.append((r, "library", lib))
    finally:
        lib.close()
    hits = []
    for r, source, owner in rows:
        if not trigger_matches(jload(r["trigger"]), domains):
            continue
        if not scope_matches(jload(r["scope"]), scope, bool(c.get("retrieval", {}).get("require_scope_match", True))):
            continue
        hits.append((_rank_of(r, domains), r["experience_id"], source, r["statement"], jload(r["scope"])))
    hits.sort(key=lambda h: h[0], reverse=True)
    return [{"experience_id": h[1], "source": h[2], "statement": h[3], "scope": h[4]} for h in hits[:top_k]]


def record_cites(ctx, trial_id, ids, outcome):
    """试次归档时给被引用的条目记一次结果。outcome: positive 或 negative。

    条目在哪个库就更新哪个库的 stats；引用记录（experiences_cites）只在本项目的注册表里。
    """
    for eid in ids:
        owner = _reg_for(ctx, eid)
        try:
            row = owner.one("SELECT stats FROM experiences WHERE experience_id=?", eid)
            if not row:
                continue
            st = jload(row["stats"]) or {}
            key = "positive" if outcome == "positive" else "negative"
            st["cited"] = st.get("cited", 0) + 1
            st[key] = st.get(key, 0) + 1
            owner.run("UPDATE experiences SET stats=? WHERE experience_id=?", jdump(st), eid)
        finally:
            if owner is not ctx.reg:
                owner.close()
        ctx.reg.run("INSERT INTO experiences_cites(trial_id, experience_id, outcome, at) VALUES(?,?,?,?)",
                    trial_id, eid, outcome, util.now())


def invalidate(ctx, exp_id, reason):
    """作废一条，并让依赖它的条目进入待复核。"""
    reg = _reg_for(ctx, exp_id)
    try:
        row = reg.one("SELECT * FROM experiences WHERE experience_id=?", exp_id)
        if not row:
            raise LookupError("没有这条经验：" + str(exp_id))
        reg.run("UPDATE experiences SET note=? WHERE experience_id=?", reason, exp_id)
        reg.transition("experiences", "experience_id", exp_id, "invalidated", state.EXPERIENCE_TRANSITIONS,
                        actor="human", detail={"reason": reason})
        for dep in reg.all("SELECT experience_id, depends_on FROM experiences WHERE status='valid'"):
            if exp_id in (jload(dep["depends_on"]) or []):
                reg.transition("experiences", "experience_id", dep["experience_id"], "needs_review",
                               state.EXPERIENCE_TRANSITIONS, actor="engine", detail={"because": exp_id})
        ctx.reg.log("human", "experience_invalidated", exp_id, {"reason": reason})
    finally:
        if reg is not ctx.reg:
            reg.close()
