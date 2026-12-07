"""外环：经验到 skill。提案 → 回放 → 人批 → 发布试用版 → 迁移评测 → 已验证版。

提案、发布记录、skill 使用记录都存成文件，进 git；不再用 sqlite。
回放只占 CPU：看提案有没有把已知的决策弄坏。它回答不了「提案有没有用」，那由迁移评测回答。
"""
import json
import re
from pathlib import Path

from engine import common
from engine import experience as exp
from engine import metrics as metrics_mod
from engine import util
from engine import yamllite

BETTER = {"up": lambda a, b: a > b, "down": lambda a, b: a < b}
FIELDS = ("proposal_id", "project", "layer", "target", "change", "diff", "claim", "evidence",
          "status", "replay", "transfer", "approved_by", "version", "created_at", "note")


def _dir(ctx) -> Path:
    return Path(ctx.skill_dir) / "experience" / "proposals"


def _files(ctx) -> list:
    d = _dir(ctx)
    return sorted(d.glob("*.md")) if d.is_dir() else []


def _parse(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    parts = text.split("---", 2)
    if not text.startswith("---") or len(parts) < 3:
        raise ValueError("提案文件缺 frontmatter：" + path.name)
    fm = yamllite.loads(parts[1]) or {}
    if not isinstance(fm, dict):
        raise ValueError("提案文件 frontmatter 不是映射：" + path.name)
    return fm


def _render(p: dict) -> str:
    lines = ["---"]
    for k in FIELDS:
        if k in p and p[k] is not None:
            lines.append("%s: %s" % (k, json.dumps(p[k], ensure_ascii=False)))
    lines.append("---")
    body = str(p.get("note") or "").strip()
    diff = p.get("diff")
    if diff:
        try:
            d = yamllite.loads(diff) if isinstance(diff, str) else diff
        except yamllite.YamlError:
            d = None
        if isinstance(d, dict) and isinstance(d.get("old"), str) and isinstance(d.get("new"), str):
            body += "\n\n## 改动\n\n原：\n\n    %s\n\n新：\n\n    %s" % (
                d["old"].replace("\n", "\n    "), d["new"].replace("\n", "\n    "))
        elif isinstance(diff, str):
            body += "\n\n## 改动\n\n" + diff
    return "\n".join(lines) + "\n\n# %s %s\n\n%s\n" % (
        p.get("proposal_id", ""), p.get("target", ""), body)


def _save(ctx, p: dict) -> None:
    d = _dir(ctx)
    d.mkdir(parents=True, exist_ok=True)
    path = d / ("%s.md" % p["proposal_id"])
    path.write_text(_render(p), encoding="utf-8")


def load_all(ctx) -> list:
    out = []
    for f in _files(ctx):
        try:
            p = _parse(f)
        except (ValueError, yamllite.YamlError):
            continue
        if p.get("project") in (None, ctx.contract["contract_id"]):
            out.append(p)
    return out


def next_id(ctx) -> str:
    n = 0
    for f in _files(ctx):
        m = re.match(r"^p(\d+)$", f.stem)
        if m:
            n = max(n, int(m.group(1)))
    return "p%03d" % (n + 1)


def create(ctx, p) -> dict:
    """收下一条提案，编号、项目、状态和创建时间由引擎写。"""
    row = dict(p)
    row["proposal_id"] = row.get("proposal_id") or next_id(ctx)
    row["project"] = ctx.contract["contract_id"]
    row["status"] = "proposed"
    row["created_at"] = util.now()
    _save(ctx, row)
    return row


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _with_status(ctx, statuses):
    return [p for p in load_all(ctx) if p.get("status") in statuses]


def pending(ctx) -> dict:
    """等人处理的提案和已发布的试用版。"""
    rows = _with_status(ctx, ("replayed", "approved", "released_trial"))
    return {"awaiting": [r for r in rows if r["status"] in ("replayed", "approved")],
            "released": [r for r in rows if r["status"] == "released_trial"]}


def replay_one(ctx, p) -> dict:
    layer, change = p["layer"], p["change"]
    reg = ctx.reg
    if layer == "L1" and change == "add" and str(p["target"]).startswith("x"):
        row = exp.get(ctx, p["target"])
        if not row or row.get("status") != "valid":
            return {"ran": 0, "worse": 0, "note": "经验条目不存在或已不在有效状态"}
        adopted = reg.all("SELECT t.trial_id, t.generator, t.cited_experiences FROM trials t JOIN adopted a ON a.trial_id=t.trial_id"
                          " WHERE t.kind='normal'")
        top_k = int(ctx.contract.get("retrieval", {}).get("top_k", 8))
        ran = worse = 0
        for t in adopted:
            cited = set(json.loads(t["cited_experiences"] or "[]"))
            if not cited:
                continue
            # 这条经验在本项目里本来就能检索到。模拟一个自己没有这条经验的项目：回放前把它剔掉再看前 k 名
            before = {e["experience_id"] for e in exp.retrieve(ctx, [t["generator"]], top_k + 1)} - {p["target"]}
            after = {e["experience_id"] for e in exp.retrieve(ctx, [t["generator"]], top_k)}
            ran += 1
            worse += len(cited & (before - after))
        return {"ran": ran, "worse": worse, "note": "被采纳的试次里，原先引用的条目被挤出前 k 的次数"}
    if layer == "L2" and str(p["target"]).endswith("ranking.yaml"):
        try:
            w = yamllite.loads(p["diff"])
        except yamllite.YamlError:
            return {"ran": 0, "worse": 1, "note": "diff 解析不了"}
        if not isinstance(w, dict) or not w or any(k not in ("gain", "confidence", "cost") or not isinstance(v, (int, float)) for k, v in w.items()):
            return {"ran": 0, "worse": 1, "note": "diff 只能含 gain、confidence、cost 三个数值"}
        new_w = dict(common.ranking_weights(ctx), **w)
        batches = {}
        for t in reg.all("SELECT * FROM trials WHERE kind='normal' AND generator!='audit' AND candidate_id IS NOT NULL"):
            batches.setdefault(t["created_at"], []).append(t)
        ran = worse = 0
        for group in batches.values():
            if len(group) < 2:
                continue
            ran += 1
            adopted = {r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted")}
            for a in group:
                for b in group:
                    if a["trial_id"] == b["trial_id"] or a["trial_id"] not in adopted or b["trial_id"] in adopted:
                        continue  # 只比「被采纳的对没被采纳的」，和编号先后无关
                    if common.rank(ctx, a) > common.rank(ctx, b) and common.rank(ctx, a, new_w) < common.rank(ctx, b, new_w):
                        worse += 1
        return {"ran": ran, "worse": worse, "note": "重排历史批次时，被采纳的试次掉到未采纳试次之后的次数"}
    if change in ("edit", "delete") or layer == "L0":
        path = Path(ctx.skill_dir) / str(p["target"])
        if not path.is_file() or not str(p["target"]).startswith(("roles/", "knowledge/", "strategies/")):
            return {"ran": 0, "worse": 1, "note": "目标不在可改的 L0 到 L2 文件里：%s" % p["target"]}
        text = path.read_text(encoding="utf-8")
        if change == "delete":
            return {"ran": 1, "worse": 0 if p["diff"] in text else 1, "note": "要删的文字在文件里找得到才算可应用"}
        d = yamllite.loads(p["diff"])
        ok = isinstance(d, dict) and isinstance(d.get("old"), str) and isinstance(d.get("new"), str) and d["old"] and text.count(d["old"]) == 1
        return {"ran": 1, "worse": 0 if ok else 1, "note": "edit 的 diff 要是 {old: 原文, new: 新文}，且原文在文件里恰好出现一次"}
    return {"ran": 0, "worse": 1, "note": "不认识的提案类型"}


def replay_all(ctx) -> list:
    out = []
    for p in _with_status(ctx, ("proposed",)):
        r = replay_one(ctx, p)
        p["status"] = "replayed" if r["worse"] == 0 else "revoked"
        p["replay"] = r
        _save(ctx, p)
        out.append(dict(proposal_id=p["proposal_id"], layer=p["layer"], target=p["target"], status=p["status"], replay=r))
    return out


def _get(ctx, pid):
    for p in load_all(ctx):
        if p.get("proposal_id") == pid:
            return p
    raise LookupError("没有这个提案：" + str(pid))


def _move(ctx, p, status, **extra):
    if status not in ("replayed", "approved", "released_trial", "validated", "revoked"):
        raise ValueError("不认识的状态：" + status)
    p.update(extra)
    p["status"] = status
    _save(ctx, p)
    return p


def approve(ctx, pid, approver) -> dict:
    if not str(approver or "").strip():
        raise ValueError("要写批准人")
    p = _get(ctx, pid)
    if p["status"] != "replayed":
        raise ValueError("提案 %s 现在是 %s，只有回放通过的可以批准" % (pid, p["status"]))
    return _move(ctx, p, "approved", approved_by=approver)


def revoke(ctx, pid, approver, note) -> dict:
    p = _get(ctx, pid)
    return _move(ctx, p, "revoked", note=note, approved_by=None)


def _apply_text(skill_dir, p):
    path = Path(skill_dir) / str(p["target"])
    if p["change"] == "add":
        path.parent.mkdir(parents=True, exist_ok=True)
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(text.rstrip("\n") + "\n\n" + p["diff"].rstrip("\n") + "\n", encoding="utf-8")
    else:
        d = yamllite.loads(p["diff"])
        text = path.read_text(encoding="utf-8")
        if p["change"] == "delete":
            if p["diff"] not in text:
                raise ValueError("要删的文字在文件里找不到")
            text = text.replace(p["diff"], "", 1)
        else:
            if not isinstance(d, dict) or text.count(d.get("old", "")) != 1:
                raise ValueError("原文在文件里不是恰好出现一次")
            text = text.replace(d["old"], d["new"], 1)
        path.write_text(text, encoding="utf-8")


def _releases(ctx) -> list:
    p = Path(ctx.skill_dir) / "experience" / "releases.md"
    if not p.is_file():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 4 and re.match(r"^v\d{3}$", cells[0]):
            rows.append({"version": cells[0], "proposal_id": cells[1], "project": cells[2], "at": cells[3]})
    return rows


def release(ctx, pid, approver) -> dict:
    """人批后发布试用版。L1 的经验进共享库；L0、L2 的文字改动应用到 skill 文件。"""
    p = _get(ctx, pid)
    if p["status"] != "approved":
        raise ValueError("提案 %s 现在是 %s，要人批准后才能发布" % (pid, p["status"]))
    seq = len(_releases(ctx)) + 1
    version = "v%03d" % seq
    if p["layer"] == "L1" and p["change"] == "add":
        row = exp.get(ctx, p["target"])
        if not row or row.get("status") != "valid":
            raise ValueError("经验条目不在有效状态，不能发布")
        seed = {k: v for k, v in row.items()
                if k in ("kind", "statement", "trigger", "scope", "evidence", "supersedes", "depends_on", "body")}
        eid = exp.insert_entry(ctx, seed, "valid",
                               origin={"project": ctx.contract["contract_id"], "experience": row["experience_id"]},
                               reviewed_by=approver, prefix="L")
        p["note"] = (p.get("note") or "") + ("\n发布为共享条目 %s" % eid)
    elif p["layer"] == "L2" and str(p["target"]).endswith("ranking.yaml"):
        w = dict(common.ranking_weights(ctx), **yamllite.loads(p["diff"]))
        path = Path(ctx.skill_dir) / "strategies" / "ranking.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(w, indent=2) + "\n", encoding="utf-8")
    else:
        _apply_text(ctx.skill_dir, p)
    _move(ctx, p, "released_trial", version=version, approved_by=approver)
    d = Path(ctx.skill_dir) / "experience"
    d.mkdir(parents=True, exist_ok=True)
    log = d / "releases.md"
    if not log.is_file():
        log.write_text("# skill 发布记录\n\n| 版本 | 提案 | 项目 | 时间 |\n|---|---|---|---|\n", encoding="utf-8")
    text = log.read_text(encoding="utf-8")
    text = text.rstrip("\n") + "\n| %s | %s | %s | %s |\n" % (version, pid, ctx.contract["contract_id"], util.now())
    log.write_text(text, encoding="utf-8")
    return p
    return p


def current_seq(ctx) -> int:
    """当前 skill 发布序号（releases.md 的行数）。"""
    return len(_releases(ctx))


def skill_uses(ctx) -> list:
    p = Path(ctx.skill_dir) / "experience" / "skill_use.md"
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[0].startswith(("C:/", "C:\\", "/")):
            out.append({"project": cells[0], "release_version": cells[1], "at": cells[2]})
    return out


def record_skill_use(ctx, version, project=None) -> None:
    d = Path(ctx.skill_dir) / "experience"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "skill_use.md"
    project = str(project or ctx.root)
    rows = skill_uses(ctx)
    rows = [r for r in rows if r["project"] != project]
    rows.append({"project": project, "release_version": str(version or 0), "at": util.now()})
    lines = ["# skill 使用记录", "", "| 项目 | 发布版本 | 时间 |", "|---|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %s |" % (r["project"], r["release_version"], r["at"]))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def transfer_check(ctx) -> dict:
    """迁移评测：比较用这一版前后的项目，提案声称的效果有没有出现。"""
    from engine.project import Project
    out = []
    rows = _with_status(ctx, ("released_trial",))
    uses = skill_uses(ctx)
    for p in rows:
        claim = p.get("claim") or {}
        metric, expect = claim["metric"], claim["expected"]
        before, after, detail = [], [], []
        for u in uses:
            path = Path(u["project"])
            if not (path / "state.db").is_file() or not (path / "contract.yaml").is_file():
                continue
            try:
                other = Project(path, skill_dir=ctx.skill_dir)
                try:
                    other.require_contract()
                    m = metrics_mod.compute(other)[metric]
                finally:
                    other.close()
            except Exception:
                continue
            if not _num(m):
                continue
            ver = int(str(u["release_version"] or 0))
            group = after if (p.get("version") and ver >= int(p["version"][1:])) else before
            group.append(m)
            detail.append({"project": path.name, "release_seq": ver, "metric": m})
        mean = lambda xs: sum(xs) / len(xs) if xs else None
        better = bool(after and before and BETTER[expect](mean(after), mean(before)))
        worse = bool(after and before and BETTER[{"up": "down", "down": "up"}[expect]](mean(after), mean(before)))
        res = {"projects": detail, "mean_before": mean(before), "mean_after": mean(after), "better": better, "worse": worse}
        if better and not worse:
            _move(ctx, p, "validated", transfer=res)
            status = "validated"
        elif worse and len(after) >= 2:
            _move(ctx, p, "revoked", transfer=res)
            status = "revoked"
        else:
            p["transfer"] = res
            _save(ctx, p)
            status = p["status"]
        out.append(dict(res, proposal_id=p["proposal_id"], status=status))
    return {"checks": out}
