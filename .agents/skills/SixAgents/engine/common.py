"""编排器和各步共用的小函数：champion、排序权重、审计状态、工具层版本。"""
import hashlib
from pathlib import Path

from engine import yamllite


class FlowError(Exception):
    def __init__(self, violations):
        super().__init__("；".join(violations))
        self.violations = list(violations)


def champion_row(ctx):
    return ctx.reg.one("SELECT * FROM champion ORDER BY id DESC LIMIT 1")


def baseline_trial(ctx):
    ch = champion_row(ctx)
    return ch["baseline_trial"] if ch else None


def card_path(ctx, trial):
    return ctx.trial_dir(trial["trial_id"]) / "card.yaml"


def ranking_weights(ctx) -> dict:
    """L2 策略：排序权重。写在 skill 的 strategies/ranking.yaml，文件坏了就用默认值并记一笔。"""
    w = {"gain": 1.0, "confidence": 0.5, "cost": 0.5}
    p = ctx.skill_dir / "strategies" / "ranking.yaml"
    if p.is_file():
        try:
            user = yamllite.load_file(p) or {}
            for k in w:
                if k in user and isinstance(user[k], (int, float)):
                    w[k] = user[k]
        except yamllite.YamlError as ex:
            ctx.reg.meta_set("ranking_error", str(ex))
    return w


def primary_median(ctx, trial_key):
    p = ctx.contract["goal"]["primary"]
    row = ctx.reg.one("SELECT median FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?", trial_key, p)
    return row["median"] if row else None


def rank(ctx, trial, weights=None, cand=None) -> float:
    """B3 排序分：预期收益、把握、代价三项加权。越高越先上机。"""
    w = weights or ranking_weights(ctx)
    c = ctx.contract
    cand = cand or (ctx.reg.one("SELECT * FROM candidates WHERE candidate_id=?", trial["candidate_id"]) if trial["candidate_id"] else None)
    if not cand:
        return 0.0
    from engine.registry import jload
    exp = (jload(cand["expected"]) or {}).get(c["goal"]["primary"])
    base = primary_median(ctx, baseline_trial(ctx) or "")
    gain = 0.0
    if isinstance(exp, dict) and isinstance(exp.get("range"), list) and base:
        sgn = 1 if c["metrics"][c["goal"]["primary"]]["direction"] == "lower" else -1
        gain = max(0.0, (base - sum(exp["range"]) / 2) * sgn / base * 100)
    cost = {"low": 0.0, "mid": 0.3, "high": 0.7}.get(cand["cost_tier"], 0.7)
    return round(w["gain"] * gain + w["confidence"] * float(cand["confidence"] or 0) - w["cost"] * cost, 6)


def audit_required(ctx) -> bool:
    """上机前要不要评测器审计。默认不要：评测走固定的流程，评分只读原始文件，默认假设子代理不作弊。
    契约的必停点（autonomy.mandatory_stops）里列了 audit 的项目才要。自测用的临时项目一律不要。"""
    if getattr(ctx, "self_test", False):
        return False
    stops = ((getattr(ctx, "_contract", None) or {}).get("autonomy") or {}).get("mandatory_stops") or []
    return "audit" in stops


def audit_ok(ctx) -> bool:
    """就审计这一项，项目现在能不能上机出租约。要求审计的项目，要有当前工具层指纹下一条通过的审计。"""
    if not audit_required(ctx):
        return True
    row = ctx.reg.one("SELECT * FROM audits ORDER BY id DESC LIMIT 1")
    return bool(row and row["passed"] and row["harness_sha256"] == ctx.harness)


def skill_version(skill_dir) -> str:
    """L0 到 L2 文件的指纹，用来记每个项目用的是哪一版 skill。"""
    h = hashlib.sha256()
    root = Path(skill_dir)
    for sub in ("roles", "strategies", "generators", "knowledge"):
        d = root / sub
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if p.is_file() and p.suffix in (".md", ".yaml", ".yml", ".json"):
                h.update(str(p.relative_to(root)).encode("utf-8"))
                h.update(p.read_bytes())
    return h.hexdigest()[:16]


def range_ok(r) -> bool:
    from engine.contract import _num
    return isinstance(r, list) and len(r) == 2 and _num(r[0]) and _num(r[1]) and r[0] <= r[1]


def criteria_errors(crits, c, require_primary=True) -> list:
    """验收标准必须能用数据判定：每条有契约里的指标、认识的比较符和对应的值。"""
    e = []
    if not (isinstance(crits, list) and crits):
        return ["acceptance 要是非空列表"]
    seen_primary = False
    for i, x in enumerate(crits):
        if not isinstance(x, dict):
            e.append("acceptance[%d] 不是映射" % i)
            continue
        m, op = x.get("metric"), x.get("op")
        if m not in c["metrics"]:
            e.append("acceptance[%d] 的指标 %s 不在契约里" % (i, m))
        if op in ("lt", "le", "gt", "ge", "within_pct"):
            from engine.contract import _num
            if not _num(x.get("value")):
                e.append("acceptance[%d] 的 %s 要有数值 value" % (i, op))
        elif op == "between":
            if not range_ok(x.get("range")):
                e.append("acceptance[%d] 的 between 要有 range: [下限, 上限]" % i)
        else:
            e.append("acceptance[%d] 的 op 不认识：%s" % (i, op))
        if m == c["goal"]["primary"]:
            seen_primary = True
    if require_primary and not seen_primary:
        e.append("验收标准里要有主指标 %s 的一条" % c["goal"]["primary"])
    return e
