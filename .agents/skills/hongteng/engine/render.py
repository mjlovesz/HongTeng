"""渲染：注册表 → 人看的 Markdown。只读，不再手写。"""
from pathlib import Path

from engine import common
from engine import experience as exp
from engine import metrics
from engine import scheduler
from engine.registry import jload


def _status_cn(s):
    return {"queued": "排队", "planned": "卡已冻结", "prepared": "已就绪", "deferred": "等卡", "leased": "已租卡",
            "running": "测量中", "scored": "已评分", "summarized": "已总结", "archived": "已归档", "invalid": "无效",
            "closed": "已关闭", "rejected": "已拒绝"}.get(s, s)


def _outcome_cn(summ) -> str:
    if not summ:
        return "—"
    name = {"as_expected": "符合预期", "partial": "有提升，没到预期", "no_effect": "没效果或更差"}.get(summ["outcome"],
                                                                                    summ["outcome"])
    return name + ("，达到自提目标" if summ["met_target"] else "，没达到自提目标")


def render(ctx) -> Path:
    reg, c = ctx.reg, ctx.contract
    lines = ["# %s：引擎状态" % c["contract_id"], "",
             "本文件由编排器从注册表生成，不要手改。", ""]
    ch = common.champion_row(ctx)
    s = scheduler.budget_state(ctx)
    lines += ["## 当前", "",
              "- 阶段：%s（内环停止原因：%s）" % (reg.meta_get("phase"), reg.meta_get("inner_stop") or "无"),
              "- 预算：批准 %.0f 分钟，已用 %.0f，剩余 %.0f" % (s["approved_minutes"], s["used_minutes"], s["remaining_minutes"]),
              "- 工作点：并发 %s" % reg.meta_get("work_point"),
              "- 内环：第 %s 轮" % (reg.meta_get("round") or 1),
              "- champion：版本 %s，基线试次 %s，组合 %s%s" % (
                  ch["version"], ch["baseline_trial"], ", ".join(jload(ch["trial_ids"]) or []) or "无",
                  "，已通过终验" if ch and ch["run_id"] else "，未经终验") if ch else "- 还没有 champion", ""]
    if ch:
        key = ch["score_key"] or ch["baseline_trial"]
        run = reg.one("SELECT run_id FROM runs WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", key)
        lines += ["| 指标 | 中位数 | 波动范围 |", "|---|---|---|"]
        for r in reg.all("SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND run_id=? AND scope='work_point'", key, run["run_id"] if run else ""):
            lines.append("| %s | %.6g | %.6g 到 %.6g |" % (r["metric"], r["median"], r["lo"], r["hi"]))
        lines.append("")
    lines += ["## 试次", "", "| 试次 | 标题 | 状态 | 结果 | 裁定 | 归因 | 主指标实际 | 预期 |",
              "|---|---|---|---|---|---|---|---|"]
    primary = c["goal"]["primary"]
    for t in reg.all("SELECT * FROM trials ORDER BY rowid"):
        v = reg.one("SELECT attribution, adopt FROM verdicts WHERE trial_id=?", t["trial_id"])
        sc = reg.one("SELECT median, in_expected FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?"
                     " AND run_id=(SELECT MAX(run_id) FROM scores WHERE trial_id=?)", t["trial_id"], primary, t["trial_id"])
        summ = reg.one("SELECT outcome, met_target FROM summaries WHERE trial_id=?", t["trial_id"])
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            t["trial_id"], t["title"], _status_cn(t["status"]), _outcome_cn(summ),
            ("采纳" if v["adopt"] else "不采纳") if v else "—", v["attribution"] if v else "—",
            "%.6g" % sc["median"] if sc and sc["median"] is not None else "—",
            "区间外" if sc and sc["in_expected"] == 0 else ("区间内" if sc and sc["in_expected"] == 1 else "—")))
    lines += ["", "## 经验条目", "", "| 编号 | 类型 | 结论 | 状态 | 检索 | 引用（正/负） |", "|---|---|---|---|---|---|"]
    for e in exp.load_entries(ctx):
        st = e.get("stats") or {}
        lines.append("| %s | %s | %s | %s | %s | %s / %s |" % (
            e["experience_id"], e["kind"], e["statement"], e["status"], st.get("retrieved", 0), st.get("positive", 0), st.get("negative", 0)))
    lines += ["", "## 度量", "", "| 度量 | 值 |", "|---|---|"]
    for k, v in metrics.compute(ctx).items():
        lines.append("| %s | %s |" % (k, v))
    lines += ["", "## 任务", "", "| 任务 | 类型 | 对象 | 状态 | 尝试 |", "|---|---|---|---|---|"]
    for t in reg.all("SELECT * FROM tasks ORDER BY rowid"):
        lines.append("| %s | %s | %s | %s | %s |" % (t["task_id"], t["kind"], t["ref"] or "—", t["status"], t["attempts"]))
    path = ctx.root / "STATE.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
