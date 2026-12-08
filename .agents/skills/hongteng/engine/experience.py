"""经验库：一条经验一份 Markdown，frontmatter 写字段，正文写结论和细节。

共享库在 `<skill>/experience/entries/`（L 开头），项目库在 `<项目>/experience/entries/`（x 开头）。
文件直接进 git，版本控制靠提交记录；引擎不再把经验写进 sqlite。
检索按触发条件和作用域匹配，未审的条目不入检索。前提被推翻时，依赖它的条目标为待复核。
"""
import json
import re
from pathlib import Path

from engine import state
from engine import util
from engine import yamllite

KINDS = ("pitfall", "practice", "corrected", "checkpoint")
FIELDS = ("experience_id", "kind", "status", "statement", "scope", "trigger", "evidence", "stats",
          "supersedes", "depends_on", "origin", "reviewed_by", "created_at", "note")


def _entries_dir(ctx, eid) -> Path:
    if str(eid).startswith("L"):
        return Path(ctx.skill_dir) / "experience" / "entries"
    return Path(ctx.root) / "experience" / "entries"


def _slug(text) -> str:
    s = re.sub(r"[\s/\\:*?\"<>|]+", "-", str(text or "entry").strip())
    return s[:40].strip("-") or "entry"


def _files(ctx) -> list:
    out = []
    for d in (Path(ctx.root) / "experience" / "entries", Path(ctx.skill_dir) / "experience" / "entries"):
        if d.is_dir():
            out.extend(sorted(d.glob("*.md")))
    return out


def _parse(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError("经验文件缺 frontmatter：" + path.name)
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError("经验文件 frontmatter 不完整：" + path.name)
    fm = yamllite.loads(parts[1]) or {}
    if not isinstance(fm, dict):
        raise ValueError("经验文件 frontmatter 不是映射：" + path.name)
    fm["body"] = parts[2].strip()
    fm.setdefault("stats", {})
    return fm


def _render(e: dict) -> str:
    lines = ["---"]
    for k in FIELDS:
        if k in e and e[k] is not None:
            lines.append("%s: %s" % (k, json.dumps(e[k], ensure_ascii=False)))
    lines.append("---")
    statement = str(e.get("statement") or "").strip()
    note = str(e.get("note") or "").strip()
    body = (e.get("body") or "").strip()
    if not body:
        body = statement + (("\n\n" + note) if note else "")
    return "\n".join(lines) + "\n\n# " + statement.replace("\n", " ")[:80] + "\n\n" + body + "\n"


def _write(ctx, e: dict) -> Path:
    eid = e["experience_id"]
    d = _entries_dir(ctx, eid)
    d.mkdir(parents=True, exist_ok=True)
    old = _find_path(ctx, eid)
    path = old or (d / ("%s-%s.md" % (eid, _slug(e.get("statement")))))
    path.write_text(_render(e), encoding="utf-8")
    return path


def _find_path(ctx, eid):
    if not eid:
        return None
    for p in _files(ctx):
        if p.stem == eid or p.stem.startswith(str(eid) + "-"):
            return p
    return None


def _find(ctx, eid):
    p = _find_path(ctx, eid)
    if not p:
        return None, None
    return p, _parse(p)


def next_id(ctx, prefix="x") -> str:
    n = 0
    for p in _files(ctx):
        m = re.match(r"^%s(\d+)" % re.escape(prefix), p.stem)
        if m:
            n = max(n, int(m.group(1)))
    return "%s%03d" % (prefix, n + 1)


def exists(ctx, exp_id) -> bool:
    return _find_path(ctx, exp_id) is not None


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
    eid = entry.get("experience_id") or next_id(ctx, prefix)
    entry = dict(entry)
    entry.update({"experience_id": eid, "status": status, "origin": origin, "reviewed_by": reviewed_by,
                  "created_at": util.now(), "stats": entry.get("stats") or {}})
    if not isinstance(entry.get("depends_on"), list):
        entry["depends_on"] = []
    _write(ctx, entry)
    return eid


def set_status(ctx, exp_id, status, note=None, reviewed_by=None):
    """改一条经验的状态，走 EXPERIENCE_TRANSITIONS。FO 写的条目先是 pending，SE 裁定时定 valid 或 rejected。"""
    p, e = _find(ctx, exp_id)
    if not e:
        raise LookupError("没有这条经验：" + str(exp_id))
    if status not in state.EXPERIENCE_TRANSITIONS.get(e.get("status"), ()):
        from engine.registry import IllegalTransition
        raise IllegalTransition(["经验 %s 现在是 %s，不能改成 %s" % (exp_id, e.get("status"), status)])
    e["status"] = status
    if note:
        e["note"] = note
    if reviewed_by:
        e["reviewed_by"] = reviewed_by
    p.write_text(_render(e), encoding="utf-8")
    return e


def load_entries(ctx, status=None) -> list:
    out = []
    for p in _files(ctx):
        try:
            e = _parse(p)
        except (ValueError, yamllite.YamlError):
            continue
        if status and e.get("status") != status:
            continue
        e["source"] = "library" if str(e.get("experience_id", "")).startswith("L") else "project"
        e["path"] = str(p)
        out.append(e)
    return out


def get(ctx, exp_id):
    _, e = _find(ctx, exp_id)
    return e


def record_retrieved(ctx, ids):
    for eid in ids:
        p, e = _find(ctx, eid)
        if not e:
            continue
        st = e.get("stats") or {}
        st["retrieved"] = st.get("retrieved", 0) + 1
        e["stats"] = st
        p.write_text(_render(e), encoding="utf-8")


def _rank_of(e, domains) -> tuple:
    st = e.get("stats") or {}
    cited, pos = st.get("cited", 0), st.get("positive", 0)
    tr = e.get("trigger") or {}
    return (int(trigger_matches(tr, domains) and tr.get("domains") != ["*"]),
            (pos / cited) if cited else 0.5, cited, st.get("retrieved", 0))


def retrieve(ctx, domains, top_k=8, scope=None) -> list:
    """按触发条件和作用域检索，返回带来源的条目，最多 top_k 条。"""
    c = ctx.contract
    scope = scope if scope is not None else default_scope(ctx)
    hits = []
    for e in load_entries(ctx, status="valid"):
        if not trigger_matches(e.get("trigger"), domains):
            continue
        if not scope_matches(e.get("scope"), scope, bool(c.get("retrieval", {}).get("require_scope_match", True))):
            continue
        hits.append((_rank_of(e, domains), e["experience_id"], e.get("source"), e.get("statement"), e.get("scope")))
    hits.sort(key=lambda h: h[0], reverse=True)
    return [{"experience_id": h[1], "source": h[2], "statement": h[3], "scope": h[4]} for h in hits[:top_k]]


def record_cites(ctx, trial_id, ids, outcome):
    """试次归档时给被引用的条目记一次结果。outcome: positive 或 negative。

    统计写回条目文件的 frontmatter；引用明细追加到项目的 experience/cites.jsonl。
    """
    for eid in ids:
        p, e = _find(ctx, eid)
        if not e:
            continue
        st = e.get("stats") or {}
        st["cited"] = st.get("cited", 0) + 1
        st["positive" if outcome == "positive" else "negative"] = \
            st.get("positive" if outcome == "positive" else "negative", 0) + 1
        e["stats"] = st
        p.write_text(_render(e), encoding="utf-8")
        d = Path(ctx.root) / "experience"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "cites.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"trial_id": trial_id, "experience_id": eid, "outcome": outcome, "at": util.now()},
                               ensure_ascii=False) + "\n")


def invalidate(ctx, exp_id, reason):
    """作废一条，并让依赖它的条目进入待复核。"""
    p, e = _find(ctx, exp_id)
    if not e:
        raise LookupError("没有这条经验：" + str(exp_id))
    if "invalidated" not in state.EXPERIENCE_TRANSITIONS.get(e.get("status"), ()):
        from engine.registry import IllegalTransition
        raise IllegalTransition(["经验 %s 现在是 %s，不能再作废" % (exp_id, e.get("status"))])
    e["status"] = "invalidated"
    e["note"] = reason
    p.write_text(_render(e), encoding="utf-8")
    for dep in load_entries(ctx, status="valid"):
        if exp_id in (dep.get("depends_on") or []):
            dp = Path(dep["path"])
            dep["status"] = "needs_review"
            dep["note"] = "前提 %s 已作废，待复核" % exp_id
            dp.write_text(_render(dep), encoding="utf-8")
    ctx.reg.log("human", "experience_invalidated", exp_id, {"reason": reason})


def migrate_legacy(ctx) -> dict:
    """旧项目 state.db 里的 experiences 表迁成 Markdown。旧表只读不删，已存在的条目跳过。"""
    out = {"entries": 0, "skipped": 0, "source": "state.db experiences"}
    try:
        rows = ctx.reg.all("SELECT * FROM experiences")
    except Exception:
        return out
    for r in rows:
        e = dict(r)
        if exists(ctx, e["experience_id"]):
            out["skipped"] += 1
            continue
        for k in ("trigger", "scope"):
            e[k] = yamllite.loads(e[k]) if isinstance(e.get(k), str) and e[k] else {}
        for k in ("evidence", "depends_on"):
            e[k] = yamllite.loads(e[k]) if isinstance(e.get(k), str) and e[k] else []
        e["stats"] = yamllite.loads(e["stats"]) if isinstance(e.get("stats"), str) and e["stats"] else {}
        e["origin"] = yamllite.loads(e["origin"]) if isinstance(e.get("origin"), str) and e["origin"] else {}
        _write(ctx, e)
        out["entries"] += 1
    return out
