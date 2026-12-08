"""渲染：注册表 → 离线 web。只读，不派任务、不改状态。

    render_web(ctx, out="web")

生成：
  index.html          总体进展：阶段、指标、预算、当前任务、试次、最近事件
  stages/0..4.html     每个阶段在干什么、为什么这样做、成功标准、当前进展
  trials/<id>.html     单个试次：结论、评审与跟踪、实验总结、经验、对话、预期对实际、门禁、运行记录
  about.html           系统说明：谁在做哪些事、一次循环怎么走、信任区与命令

页面不引用外部资源，双击 index.html 就能看。所有数从注册表和共享库读，手写的
文档不参与判断。生成过程不写注册表。
"""
import html
import json
import re
import sqlite3
from pathlib import Path

from engine import chain as chain_mod
from engine import common
from engine import dialog as dialog_mod
from engine import experience as exp_mod
from engine import flow
from engine import metrics as metrics_mod
from engine import proposals as proposals_mod
from engine import scheduler
from engine import util
from engine.steps import MAX_ADJUSTS, MAX_PROPOSALS_PER_ROUND
from engine.registry import jload

PHASES = [
    ("setup", "立项", "环境摸底、契约、密封载荷、基线"),
    ("inner", "内环", "SE 整体分析、FO 提案、评审、排序、实现、测量、总结、评估，一轮接一轮"),
    ("closing", "收口", "组合卡、独立终验、champion 指针"),
    ("outer", "外环", "蒸馏经验、回放、人批发布"),
    ("done", "完成", "交付、度量、等下一个项目"),
]
PHASE_KEYS = [p[0] for p in PHASES]

STOP_CN = {
    "human_stop": ("人叫停", "停止原因由人写入。卡照常释放，已发出的执行任务跑完照常归档。"),
    "budget_exhausted": ("机时耗尽", "机时账本余额为零。要再跑得人跑 add-budget。"),
    "wall_clock": ("墙钟到期", "契约里的可用窗口结束。"),
    "no_gain": ("收益递减", "连续若干试次没有改进 champion。"),
    "no_candidates": ("无候选", "连续两轮没有新候选准入，候选池也空了。"),
    "task_exhausted": ("任务重试耗尽", "同一任务连续被退回 5 次。人看过错误后跑 redo，或改掉问题再 redo。"),
    "audit_required": ("审计未通过", "契约把 audit 列为必停点，工具层还没有当前指纹下通过的评测器审计。除摸底外不发任务。"),
    "seal_required": ("密封载荷未登记", "契约要求的密封载荷还没登记。"),
    "waiting": ("在等", "没有可派的任务：等卡槽、等机时或等预算。稍后重跑 next。"),
    "final_failed": ("终验没过", "champion 不动。回内环由人跑 resume，或如实交付由人跑 deliver。"),
    "awaiting_human_approval": ("等人批", "skill 提案回放完了，等人逐条批准或撤销。"),
    "project_complete": ("项目完成", "阶段到 done。"),
    "not_initialised": ("未初始化", "先写 contract.yaml，再由人跑 approve-contract。"),
    "integrity": ("工具层变过", "和批准时的指纹不一致。人确认升级无误后重跑 approve-contract；契约要求审计的，再跑 audit。"),
    "stuck": ("卡住", "连续一百次内部动作后仍在变，检查事件日志。"),
    "unknown_phase": ("阶段不认识", "注册表里的 phase 不在引擎的认识里。"),
}

TASK_CN = {
    "survey": "环境摸底",
    "analyze": "SE 整体分析",
    "propose": "提案",
    "review_card": "评审方案",
    "plan_card": "按评审意见改方案",
    "order": "安排实验顺序",
    "implement": "实现与准备",
    "deploy": "启动服务",
    "execute": "上机测量",
    "summarize": "实验总结",
    "verdict": "评估总结",
    "track": "进展跟踪",
    "plan_final": "写组合卡",
    "review_final": "审组合卡",
    "execute_final": "独立终验",
    "distill": "蒸馏经验",
}

TASK_ROLE = {
    "survey": "Executor",
    "analyze": "Strategist",
    "propose": "FO",
    "review_card": "Reviewer",
    "plan_card": "FO",
    "order": "Strategist",
    "implement": "FO",
    "deploy": "FO",
    "execute": "Executor",
    "summarize": "FO",
    "verdict": "Strategist",
    "track": "Reviewer",
    "plan_final": "Strategist",
    "review_final": "Reviewer",
    "execute_final": "Executor",
    "distill": "Distiller",
}

TASK_STAGE = {
    "survey": "setup", "plan_final": "closing", "review_final": "closing",
    "execute_final": "closing", "distill": "outer",
}

TRIAL_STATUS = {
    "queued": ("改方案中", "dim"), "planned": ("卡已冻结", "info"), "prepared": ("已就绪", "info"),
    "deferred": ("等卡", "warn"), "leased": ("已租卡", "warn"), "deployed": ("服务已启动", "warn"),
    "running": ("测量中", "warn"), "scored": ("已评分", "info"), "summarized": ("已总结", "info"),
    "archived": ("已归档", "ok"), "invalid": ("无效", "bad"),
    "closed": ("已关闭", "bad"), "rejected": ("已拒绝", "bad"),
}

CAND_STATUS = {"proposed": ("待准入", "dim"), "admitted": ("已准入", "info"), "in_trial": ("已排试次", "warn"),
               "archived": ("已归档", "ok"), "rejected": ("已拒绝", "bad")}

TASK_STATUS = {"done": ("已完成", "ok"), "issued": ("已发出", "warn"),
               "exhausted": ("已耗尽", "bad"), "cancelled": ("已作废", "dim")}

ATTR_CN = {"consistent": "一致", "practice": "实践问题", "theory": "理论问题", "unattributed": "未归因"}

# FO 实验总结里的三类结果
OUTCOME_CN = {"as_expected": ("符合预期", "ok"), "partial": ("有提升，没到预期", "warn"),
              "no_effect": ("没效果或更差", "bad")}
EXP_STATUS = {"pending": ("待 SE 评", "warn"), "valid": ("已入库", "ok"), "rejected": ("SE 不收", "bad"),
              "needs_review": ("待复核", "warn"), "invalidated": ("已作废", "bad"), "superseded": ("被替代", "dim")}
DIALOG_KIND = {"open": ("开始", "dim"), "join": ("进场", "info"), "leave": ("离场", "dim"),
               "question": ("提问", "warn"), "answer": ("答复", "ok"), "note": ("记录", "dim"),
               "suggestion": ("微调建议", "acc"), "se_report": ("SE 分析", "acc"),
               "decision": ("结论", "acc"), "exec_request": ("请 Executor 发请求", "warn"),
               "exec_result": ("Executor 结果", "ok")}

PROP_STATUS = {"proposed": ("待回放", "dim"), "replayed": ("已回放", "info"), "approved": ("已批准", "ok"),
               "released_trial": ("试用版已发布", "ok"), "validated": ("已验证", "ok"), "revoked": ("已撤销", "bad")}

EVENT_CN = {
    "contract_approved": "契约已批", "champion_set": "champion 切换", "task_issued": "发出任务",
    "submit_accepted": "回执通过", "submit_rejected": "回执退回", "inner_stopped": "内环停止",
    "outer_started": "进入外环", "project_complete": "项目完成", "transition": "状态跳转",
    "budget_added": "追加机时", "stop_requested": "人叫停", "resumed": "回内环",
    "delivered_as_is": "如实交付", "final_abandoned": "终验作废", "task_redo": "重发任务",
    "stale_trials_rejected": "口径变更作废旧试次", "skill_use": "记录 skill 版本",
    "submit_exception": "提交异常", "task_exhausted": "任务耗尽",
    "scored": "评分完成", "lease_granted": "发放卡槽", "lease_released": "释放卡槽",
    "final_verified": "终验通过", "final_failed": "终验没过", "vault_query": "密封查询",
    "distilled": "蒸馏完成", "final_reviewed": "组合卡已审", "proposal_released": "提案已发布",
    "harness_waived": "豁免工具层检查",
    "round_started": "开新一轮", "analyzed": "SE 整体分析交回", "card_adjusted": "评审给微调意见",
    "ordered": "SE 排好顺序", "deployed": "服务已启动", "deploy_failed": "服务启动失败",
    "summarized": "实验总结交回", "tracked": "Reviewer 跟踪进展", "reviewer_stop": "Reviewer 叫停实验",
    "lease_extended": "续借机时",
}

CSS = """
:root{--bg:#fbf9f7;--panel:#ffffff;--line:#e8dfdb;--line2:#f5f0ed;--txt:#2b2426;--dim:#8c7b7e;
--acc:#b02a44;--good:#1a8a64;--bad:#d6453d;--warn:#a8740f;--info:#276f9f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",system-ui,sans-serif}
.layout{display:grid;grid-template-columns:248px 1fr;min-height:100vh}
nav{background:var(--panel);border-right:1px solid var(--line);padding:16px 12px;position:sticky;top:0;max-height:100vh;overflow:auto}
nav .brand{font-weight:750;font-size:16px;margin:0 0 6px;color:var(--acc);letter-spacing:.06em}
nav .brand small{color:var(--dim);font-size:11px;font-weight:500;margin-left:6px;letter-spacing:0}
nav .sub{color:var(--dim);font-size:12px;margin-bottom:10px;word-break:break-all}
nav h2{font-size:11px;color:var(--dim);margin:16px 0 4px;letter-spacing:.08em;font-weight:600}
nav a{display:block;color:var(--txt);text-decoration:none;padding:5px 8px;border-radius:6px;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
nav a:hover{background:var(--line2)}
nav a.here{background:#fdeceb;color:var(--acc)}
nav .dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px;background:var(--line);vertical-align:1px}
nav .dot.done{background:var(--good)}
nav .dot.doing{background:var(--acc)}
nav .dot.pause{background:var(--bad)}
nav .nav-note{color:var(--dim);font-size:11px;line-height:1.6;margin:10px 4px 0;border-top:1px solid var(--line);padding-top:8px}
main{padding:24px 34px;min-width:0}
a{color:var(--info)}
h1{font-size:23px;margin:0 0 4px}
h2{font-size:17px;margin:26px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}
h2::before{content:"";display:inline-block;width:4px;height:14px;border-radius:2px;background:var(--acc);margin-right:8px;vertical-align:-1px}
h2.plain{border:0;padding:0;margin:0 0 6px;font-size:15px;color:var(--acc)}
h2.plain::before{display:none}
h3{font-size:14px;margin:16px 0 6px;color:var(--dim)}
p{margin:7px 0}
ul,ol{margin:7px 0 10px;padding-left:22px}
li{margin:3px 0}
code{background:#f8efec;padding:1px 5px;border-radius:4px;font:12.5px ui-monospace,Consolas,monospace;color:#8f1f35}
pre{background:#fdfaf8;border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;font:12.5px/1.55 ui-monospace,Consolas,monospace}
pre code{background:none;padding:0}
blockquote{border-left:3px solid var(--acc);margin:10px 0;padding:4px 14px;color:var(--dim);background:#fdfaf8}
hr{border:0;border-top:1px solid var(--line);margin:22px 0}
.meta{color:var(--dim);font-size:13px;margin:2px 0 16px}
.muted{color:var(--dim)}
.small{font-size:12.5px}
.badge{display:inline-block;padding:0 8px;border-radius:10px;font-size:12px;border:1px solid var(--line);line-height:20px;white-space:nowrap;margin-right:5px}
.b-ok{color:var(--good);border-color:var(--good)}
.b-warn{color:var(--warn);border-color:var(--warn)}
.b-bad{color:var(--bad);border-color:var(--bad)}
.b-info{color:var(--info);border-color:var(--info)}
.b-dim{color:var(--dim)}
.b-acc{color:var(--acc);border-color:var(--acc)}
.tbl{overflow-x:auto;margin:8px 0 18px}
table{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}
th,td{border:1px solid var(--line);padding:6px 9px;text-align:left;vertical-align:top}
th{background:#f8f3f0;color:var(--dim);font-weight:600;white-space:nowrap}
tr:nth-child(even) td{background:#fcfaf9}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 17px;margin:0 0 18px;min-width:0}
.panel h2{margin-top:0}
.two{display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}
.two>section{min-width:0}
.callout{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:8px;padding:10px 15px;margin:0 0 16px;color:var(--txt)}
.callout.why{border-left-color:var(--info)}
.callout.good{border-left-color:var(--good)}
.callout.bad{border-left-color:var(--bad)}
.callout.warn{border-left-color:var(--warn)}
.md{font-size:13.5px;overflow-wrap:anywhere}
.md h3,.md h4{margin:12px 0 4px}
.md ul,.md ol{margin:4px 0 8px 20px}
.md p{margin:6px 0}
.md pre{overflow:auto}
.md table{margin:8px 0}
.callout .k{color:var(--dim);font-size:12px;letter-spacing:.04em;margin-bottom:2px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:14px 0 20px}
details.pool{margin:6px 0 18px;border:1px solid var(--line);border-radius:10px;background:var(--panel);padding:8px 14px}
details.pool>summary{cursor:pointer;color:var(--dim);font-size:13px;padding:4px 0}
details.pool h3{margin:8px 0 4px}
p.lead{color:var(--txt);font-size:14px;margin:4px 0 14px}
.flowmap{overflow-x:auto;margin:10px 0 18px;border:1px solid var(--line);border-radius:10px}
.flowmap svg{display:block;width:100%;height:auto;min-width:820px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:11px 14px}
.kpi .k{color:var(--dim);font-size:12px}
.kpi .v{font-size:25px;font-weight:650;line-height:1.25;margin-top:2px;font-variant-numeric:tabular-nums}
.kpi .s{color:var(--dim);font-size:12px;margin-top:3px}
.hero{display:grid;grid-template-columns:1.35fr 1fr;gap:14px;margin:14px 0 20px}
.hero-main{background:linear-gradient(145deg,#fff6f4,#fdeceb);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:12px;padding:16px 20px}
.hero-main .k{color:var(--dim);font-size:12px}
.hero-main .v{font-size:42px;font-weight:700;line-height:1.15;font-variant-numeric:tabular-nums;margin:2px 0;color:var(--acc)}
.hero-main .v small{font-size:15px;color:var(--dim);font-weight:400}
.hero-side{display:grid;grid-template-rows:1fr 1fr;gap:10px}
.hero-side .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.hero-side .k{color:var(--dim);font-size:12px}
.hero-side .v{font-size:19px;font-weight:600;margin-top:2px}
.phases{display:grid;grid-template-columns:repeat(5,1fr);gap:8px;margin:12px 0 22px}
.phase{display:block;background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--line);border-radius:10px;padding:9px 11px;text-decoration:none;color:var(--txt);min-width:0;transition:border-color .15s,transform .15s}
.phase:hover{border-color:var(--acc);transform:translateY(-1px)}
.phase .n{color:var(--dim);font-size:11px;display:block}
.phase .t{font-weight:650;margin-top:1px;display:block}
.phase .s{font-size:11.5px;color:var(--dim);margin-top:5px;display:block}
.phase .c{font-size:11px;color:var(--dim);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.phase.done{border-color:var(--good);border-left-color:var(--good)}
.phase.doing{border-color:var(--acc);border-left-color:var(--acc);outline:1px solid var(--acc);outline-offset:-1px}
.phase.pause{border-color:var(--bad);border-left-color:var(--bad)}
.phase.here{background:#fdeceb}
.bar{height:8px;background:var(--line2);border-radius:6px;overflow:hidden;border:1px solid var(--line);margin:7px 0}
.bar>i{display:block;height:100%;background:var(--acc);border-radius:6px}
.bar>i.good{background:var(--good)}
.bar>i.bad{background:var(--bad)}
.flow{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:10px 0 4px}
.fs{background:var(--line2);border:1px solid var(--line);border-radius:7px;padding:5px 9px;font-size:12.5px;white-space:nowrap}
.fs.now{background:#fdeceb;border-color:var(--acc);color:var(--acc)}
.fs.done{color:var(--good);border-color:rgba(26,138,100,.4)}
.ar{color:var(--dim);font-size:12px}
.now{display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}
.taskline{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.taskline .kind{font-size:17px;font-weight:650;color:var(--acc)}
.kv{display:grid;grid-template-columns:82px 1fr;gap:3px 12px;font-size:13.5px;margin:8px 0 0}
.kv dt{color:var(--dim)}
.kv dd{margin:0;min-width:0;word-break:break-word}
.role-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px;margin:10px 0 18px}
.role{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:11px 14px}
.role .n{font-weight:650;color:var(--acc)}
.role .d{font-size:12.5px;color:var(--dim);margin:3px 0 6px}
.role ul{margin:4px 0 0;padding-left:18px;font-size:13px}
.zone{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 15px}
.zone .n{font-weight:650}
.zone.write{border-top:3px solid var(--info)}
.zone.protect{border-top:3px solid var(--acc)}
.zone.seal{border-top:3px solid var(--bad)}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0 18px}
.tag-row{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0 0}
.event td{font-size:12.5px}
.event .t{color:var(--dim);white-space:nowrap}
.chain td{font-size:12.8px}
.chain .who{white-space:nowrap}
.chain .chan{white-space:nowrap}
.chain .purpose{font-weight:600}
.chain .note{color:var(--dim);font-size:11.5px;margin-top:2px}
.chain tr.group-top td{border-top:2px solid var(--line)}
.exp-card{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:11px 14px;margin:0 0 9px}
.exp-card .id{color:var(--info);font-family:ui-monospace,Consolas,monospace;font-size:13px}
.exp-card .st{font-size:13px;margin-top:4px}
details{background:var(--panel);border:1px solid var(--line);border-radius:8px;margin:8px 0}
details>summary{cursor:pointer;padding:8px 12px;font-size:13px;color:var(--dim)}
details>div{padding:2px 12px 10px}
.foot{color:var(--dim);font-size:12px;margin-top:40px;border-top:1px solid var(--line);padding-top:8px}
.nav-toggle{display:block;width:100%;text-align:left;background:none;border:0;color:var(--dim);font:13px/1.6 inherit;cursor:pointer;padding:3px 8px;margin:0 0 8px;border-radius:6px}
.nav-toggle:hover{background:var(--line2);color:var(--txt)}
.nav-toggle::before{content:"« 收起导航"}
body.nav-hidden .layout{grid-template-columns:30px 1fr}
body.nav-hidden nav{padding:8px 2px;overflow:hidden}
body.nav-hidden nav>*:not(.nav-toggle){display:none}
body.nav-hidden .nav-toggle{padding:3px 0;text-align:center}
body.nav-hidden .nav-toggle::before{content:"»"}
@media (max-width:1050px){.layout{grid-template-columns:1fr}nav{position:static;max-height:none}
body.nav-hidden .layout{grid-template-columns:1fr}body.nav-hidden nav{padding:16px 12px}
body.nav-hidden nav>*:not(.nav-toggle){display:block}.nav-toggle{display:none}
.two,.now,.hero{grid-template-columns:1fr}.phases{grid-template-columns:repeat(2,1fr)}
.grid3{grid-template-columns:1fr}main{padding:18px}}
"""


# ---------------- 小工具 ----------------

def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def fmt(x, digits=4) -> str:
    if x is None or x == "":
        return "—"
    try:
        v = float(x)
    except (TypeError, ValueError):
        return esc(x)
    if v == 0:
        return "0"
    if abs(v) >= 1000:
        return "%.1f" % v
    if abs(v) < 0.001:
        return "%.2e" % v
    return ("%." + str(digits) + "g") % v


def rng(lo, hi) -> str:
    if lo is None and hi is None:
        return "—"
    return "%s ~ %s" % (fmt(lo), fmt(hi))


def badge(text, kind="dim") -> str:
    return '<span class="badge b-%s">%s</span>' % (kind, esc(text))


def status_badge(status) -> str:
    text, kind = TRIAL_STATUS.get(status, (status, "dim"))
    return badge(text, kind)


def table(headers, rows, cls="", num_cols=()) -> str:
    head = "".join('<th%s>%s</th>' % (' class="num"' if i in num_cols else "", esc(h))
                   for i, h in enumerate(headers))
    body = []
    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            cells.append('<td%s>%s</td>' % (' class="num"' if i in num_cols else "", cell))
        body.append("<tr>%s</tr>" % "".join(cells))
    if not rows:
        body.append('<tr><td colspan="%d" class="muted">还没有记录</td></tr>' % len(headers))
    return '<div class="tbl"><table class="%s"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (
        esc(cls), head, "".join(body))


def _json(x, default=None):
    v = jload(x)
    return default if v is None else v


def _list(x) -> list:
    v = _json(x, [])
    return v if isinstance(v, list) else []


def _dict(x) -> dict:
    v = _json(x, {})
    return v if isinstance(v, dict) else {}


def _short_time(s) -> str:
    s = str(s or "")
    return s.replace("T", " ")[5:16] if len(s) >= 16 else s


def _show(v) -> str:
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return "" if v is None else str(v)


def _detail(d) -> str:
    if d is None:
        return ""
    if isinstance(d, str):
        return d[:90]
    try:
        s = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        s = str(d)
    return s[:110] + ("…" if len(s) > 110 else "")


def _event_detail(kind, d) -> str:
    """把事件 detail 翻成一句人话；不认识的照原样截断。"""
    d = d if isinstance(d, dict) else {}
    if kind == "task_issued":
        return "%s → %s%s" % (TASK_CN.get(d.get("kind"), d.get("kind")), d.get("role") or "",
                              (" · " + d["ref"]) if d.get("ref") else "")
    if kind in ("submit_accepted", "submit_rejected"):
        s = TASK_CN.get(d.get("kind"), d.get("kind") or "")
        v = d.get("violations")
        return s + ("；" + "；".join(v) if v else "")
    if kind == "transition":
        return "%s：%s → %s" % (d.get("table") or "", d.get("from") or "", d.get("to") or "")
    if kind == "scored":
        return "run %s，%s" % (d.get("run_id") or "", "可采纳" if d.get("eligible") else "不可采纳")
    if kind == "lease_granted":
        return "%s，批准 %s 分钟" % (d.get("slot_id") or "", d.get("approved_minutes") or "")
    if kind == "vault_query":
        return "%s：答对 %s / %s" % (d.get("payload") or "", d.get("correct"), d.get("n"))
    if kind == "final_verified":
        return "通过" if d.get("passed") else "没过"
    if kind == "distilled":
        return "%s 条提案" % d.get("proposals")
    if kind == "contract_approved":
        return "v%s，哈希 %s…" % (d.get("version"), str(d.get("sha256") or "")[:12])
    if kind == "inner_stopped":
        return STOP_CN.get(d.get("reason"), (d.get("reason"), ""))[0]
    if kind == "proposal_released":
        return str(d.get("version") or "")
    if kind in ("card_approved", "card_rejected", "card_adjusted"):
        return str(d.get("comments") or "")
    if kind == "ordered":
        return "、".join(d.get("order") or [])
    if kind == "tracked":
        return str({"continue": "继续", "adjust": "微调", "stop": "停止"}.get(d.get("decision"), d.get("decision")))
    if kind == "summarized":
        return "%s，%s自提目标" % (OUTCOME_CN.get(d.get("outcome"), (d.get("outcome"), ""))[0],
                                "达到" if d.get("met_target") else "没达到")
    if kind == "verdict" and d.get("summary_ok") is not None:
        return "总结%s" % ("合理" if d.get("summary_ok") else "不合理")
    if kind == "deployed":
        return str(d.get("endpoint") or "")
    if kind == "deploy_failed":
        return "；".join(d.get("errors") or [])[:100]
    if kind == "reviewer_stop":
        return "%s，释放 %s 分钟" % (d.get("why"), fmt(d.get("minutes")))
    if kind == "lease_extended":
        return "+%s 分钟，批到 %s 分钟" % (fmt(d.get("minutes")), fmt(d.get("approved_minutes")))
    if kind in ("round_started", "analyzed"):
        return "第 %s 轮" % d.get("round")
    return _detail(d)



def _sealed_payloads(ctx) -> dict:
    p = Path(ctx.tasks_root) / "vault" / "vault.db"
    if not p.is_file():
        return {}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.as_posix(), uri=True)
        con.row_factory = sqlite3.Row
        try:
            return {r["name"]: dict(r) for r in con.execute("SELECT * FROM payloads").fetchall()}
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _vault_queries(ctx, ids) -> dict:
    ids = [i for i in ids if i]
    p = Path(ctx.tasks_root) / "vault" / "vault.db"
    if not ids or not p.is_file():
        return {}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.as_posix(), uri=True)
        con.row_factory = sqlite3.Row
        try:
            marks = ",".join("?" * len(ids))
            return {r["query_id"]: dict(r) for r in con.execute(
                "SELECT * FROM queries WHERE query_id IN (%s)" % marks, ids).fetchall()}
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _wp_scores(ctx, tid, run_id=None) -> dict:
    if run_id:
        rows = ctx.reg.all("SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND run_id=? AND scope='work_point'",
                           tid, run_id)
    else:
        rows = ctx.reg.all("SELECT metric, median, lo, hi FROM scores WHERE trial_id=? AND scope='work_point'", tid)
    return {r["metric"]: dict(r) for r in rows}


def _accuracy_line(ctx, run_row, base_run=None) -> str:
    """精度一行：小集、中集、全量，带基线与容差。只给分数和题数，不给 query 编号。"""
    acc = jload(run_row["accuracy"]) if run_row and run_row.get("accuracy") else {}
    if not isinstance(acc, dict) or not acc:
        return "—"
    base = jload(base_run["accuracy"]) if base_run and base_run.get("accuracy") else {}
    base = base if isinstance(base, dict) else {}
    acc_c = ctx.contract.get("accuracy") or {}
    parts = []
    small = acc.get("small") or {}
    if small.get("n"):
        n = int(small["n"])
        got = round(float(small.get("score") or 0) * n)
        b = (base.get("small") or {})
        bn = int(b.get("n") or 0)
        bgot = round(float(b.get("score") or 0) * bn) if bn else None
        tol = (acc_c.get("small_set") or {}).get("max_drop_items")
        if bgot is not None:
            parts.append("小集 %d/%d（基线 %d，容差 %s）" % (got, n, bgot, tol if tol is not None else "—"))
        else:
            parts.append("小集 %d/%d" % (got, n))
    qs = _vault_queries(ctx, [acc.get("mid_query"), acc.get("full_query")])
    bqs = _vault_queries(ctx, [base.get("mid_query"), base.get("full_query")])
    for label, key, tol_key in (("中集", "mid_query", "mid_set_max_drop_items"),
                                ("全量", "full_query", "full_set_max_drop_items")):
        q = qs.get(acc.get(key))
        if not q:
            continue
        b = bqs.get(base.get(key))
        tol = acc_c.get(tol_key)
        if b:
            parts.append("%s %d/%d（基线 %d，容差 %s）" % (label, q["correct"], q["n"], b["correct"],
                                                          tol if tol is not None else "—"))
        else:
            parts.append("%s %d/%d" % (label, q["correct"], q["n"]))
    return "；".join(parts) if parts else "—"


def _latest_run(ctx, tid):
    r = ctx.reg.one("SELECT * FROM runs WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", tid)
    return dict(r) if r else None


def _conclusion_block(ctx, s) -> str:
    """总览第一屏：目标达没达成、交付了什么、差距多大、机时花在哪。"""
    c = ctx.contract
    base_met = ((s.get("champion") or {}).get("metrics")) or {}
    fin = ctx.reg.one("SELECT * FROM finals ORDER BY id DESC LIMIT 1")
    fin = dict(fin) if fin else None
    final_met, final_key, final_run = {}, None, None
    if fin:
        final_key = "final-%d" % fin["id"]
        final_met = _wp_scores(ctx, final_key, fin["run_id"]) or _wp_scores(ctx, final_key)
        final_run = _latest_run(ctx, final_key)
    shown = final_met or base_met
    as_is = bool(ctx.reg.meta_get("delivered_as_is"))

    primary = _primary(ctx)
    sla = (c.get("goal") or {}).get("sla") or {}
    labels = {"qps_per_card": "单卡 QPS", "ttft_ms": "TTFT 中位 ms", "tpot_ms": "TPOT 中位 ms"}

    def med(met, m):
        v = (met.get(m) or {}).get("median")
        return v

    rows = []
    if fin:
        st = {"failed": "终验没过" + ("，按如实交付" if as_is else ""),
              "passed": "终验通过", "approved": "终验通过", "planned": "待终验"}.get(fin["status"], fin["status"])
        rows.append(["交付状态", esc(st + ("；champion 仍是基线 " + (s.get("champion") or {}).get("baseline_trial", "")
                                          if fin["status"] == "failed" else ""))])
    else:
        rows.append(["交付状态", "内环进行中，还没有终验"])
    for m in ("qps_per_card", "ttft_ms", "tpot_ms"):
        b, f = med(base_met, m), med(shown, m)
        if b is None and f is None:
            continue
        if f is not None and b:
            pct = (f / b - 1) * 100 if m == "qps_per_card" else (1 - f / b) * 100
            change = ("改善 %.2f%%" % pct) if pct >= 0 else ("恶化 %.2f%%" % -pct)
        else:
            change = "—"
        tail = ""
        if m in sla and f is not None:
            tail = "；SLA %s，%s" % (_fmt_metric(m, sla[m]),
                                    "未达（差 %.1f 倍）" % (f / sla[m]) if f > sla[m] else "达标")
        rows.append([esc(labels[m]), "%s → %s（%s）%s" % (_fmt_metric(m, b), _fmt_metric(m, f), change, tail)])
    base_tid = (s.get("champion") or {}).get("baseline_trial") or ""
    base_run = _latest_run(ctx, base_tid) if base_tid else None
    acc = _accuracy_line(ctx, final_run, base_run) if final_run else _accuracy_line(ctx, base_run)
    if acc != "—":
        rows.append(["精度", esc(acc)])
    budget = s["budget"]
    rows.append(["机时", "已用 %.0f / 批准 %.0f 分钟（剩余 %.0f）" % (
        budget["used_minutes"], budget["approved_minutes"], budget["remaining_minutes"])])
    adopted = s.get("adopted") or []
    if adopted:
        rows.append(["采纳", esc("、".join(adopted))])
    out = ['<h2>结论</h2>', table(["项", "结果"], rows)]
    if fin and fin["status"] == "failed":
        out.append('<div class="callout"><div class="k">怎么读这页</div>'
                   '先看上面这张表：QPS 有没有涨、SLA 差多少、精度掉没掉、机时剩多少。'
                   '下面是过程和证据，用来查为什么。</div>')
    return "".join(out)


# ---------------- 状态整理 ----------------

def _phase_index(phase) -> int:
    try:
        return PHASE_KEYS.index(phase)
    except (ValueError, TypeError):
        return 0


def _stage_state(ctx, s, i) -> str:
    cur = _phase_index(s.get("phase"))
    if s.get("phase") == "done":
        return "done"
    if i < cur:
        return "done"
    if i == cur:
        if s.get("inner_stop") and i == 1:
            return "pause"
        return "doing"
    return "todo"


def _stage_count(ctx, s, key) -> str:
    reg = ctx.reg
    if key == "setup":
        b = reg.one("SELECT COUNT(*) AS n FROM trials WHERE kind='baseline'")["n"]
        ch = _champion(ctx)
        return "基线 %d 次" % b + ("，champion v%s" % ch["version"] if ch else "")
    if key == "inner":
        adopted = reg.one("SELECT COUNT(*) AS n FROM adopted")["n"]
        scored = reg.one("SELECT COUNT(*) AS n FROM trials WHERE kind='normal' AND status IN ('scored','summarized','archived')")["n"]
        return "试次 %d，采纳 %d" % (scored, adopted)
    if key == "closing":
        fin = reg.one("SELECT status FROM finals ORDER BY id DESC LIMIT 1")
        return {"passed": "终验通过", "failed": "终验没过", "planned": "组合卡在审",
                "approved": "组合卡已批，等终验", "abandoned": "旧终验已作废"}.get(fin["status"], "未开始") if fin else "未开始"
    if key == "outer":
        n = len([x for x in proposals_mod.load_all(ctx) if x.get("project") == ctx.contract["contract_id"]])
        return "提案 %d 条" % n
    if key == "done":
        return "已结束" if s.get("phase") == "done" else "未到达"
    return ""


def _champion(ctx):
    row = common.champion_row(ctx)
    return dict(row) if row else None


def _primary(ctx) -> str:
    return ctx.contract["goal"]["primary"]


def _direction(ctx, metric) -> str:
    return (ctx.contract.get("metrics", {}).get(metric) or {}).get("direction", "lower")


def _baseline_median(ctx, metric) -> tuple:
    bt = common.baseline_trial(ctx)
    if not bt:
        return None, None, None
    r = ctx.reg.one("SELECT median, lo, hi FROM scores WHERE trial_id=? AND scope='work_point' AND metric=?"
                    " ORDER BY rowid DESC LIMIT 1", bt, metric)
    return (r["median"], r["lo"], r["hi"]) if r else (None, None, None)


def _gain_pct(ctx, metric, value) -> float:
    base, _, _ = _baseline_median(ctx, metric)
    if base in (None, 0) or value is None:
        return 0.0
    sgn = 1 if _direction(ctx, metric) == "lower" else -1
    return (float(base) - float(value)) * sgn / float(base) * 100.0


def _sla_missed_text(sm) -> str:
    """基线的 SLA 未达标状态，翻成一句人话。"""
    if not isinstance(sm, dict):
        return ""
    vals = sm.get("values") or {}
    lims = sm.get("limits") or {}
    parts = ["%s 实测 %s，SLA 上限 %s" % (m, fmt(vals.get(m)), fmt(lims.get(m)))
             for m in (sm.get("metrics") or [])]
    return "；".join(parts)


def _goal_text(ctx) -> str:
    c = ctx.contract
    primary = c["goal"]["primary"]
    parts = []
    for m, x in (c["goal"].get("targets") or {}).items():
        op = "≤" if _direction(ctx, m) == "lower" else "≥"
        parts.append("%s %s %s" % (m, op, fmt(x)))
    sla = "，".join("%s ≤ %s" % (m, fmt(x)) for m, x in (c["goal"].get("sla") or {}).items())
    return "目标：%s；SLA：%s" % ("，".join(parts) or "未写", sla or "未写")


def _trial_rows(ctx) -> list:
    primary = _primary(ctx)
    out = []
    for t in ctx.reg.all("SELECT * FROM trials ORDER BY rowid"):
        v = ctx.reg.one("SELECT adopt, attribution, summary_ok FROM verdicts WHERE trial_id=?", t["trial_id"])
        sc = ctx.reg.one("SELECT median, gain, in_expected FROM scores WHERE trial_id=? AND scope='work_point'"
                         " AND metric=? ORDER BY rowid DESC LIMIT 1", t["trial_id"], primary)
        card = _dict(t["card"])
        exp = ((card.get("expected") or {}).get(primary) or {}) if isinstance(card.get("expected"), dict) else {}
        summ = ctx.reg.one("SELECT outcome, met_target, experiences FROM summaries WHERE trial_id=?", t["trial_id"])
        out.append({"t": t, "v": v, "sc": sc, "expected": exp, "summ": dict(summ) if summ else None})
    return out


def _task_rows(ctx) -> list:
    return [dict(r) for r in ctx.reg.all("SELECT * FROM tasks ORDER BY rowid")]


def _current_tasks(ctx) -> list:
    """在途的任务，按发出的先后。能派的活并行派，所以同时可能有多个。"""
    out = []
    for row in ctx.reg.all("SELECT * FROM tasks WHERE status='issued' ORDER BY rowid"):
        out.append({"row": dict(row), "spec": _dict(row["spec"])})
    return out


def _now_kinds(ctx) -> set:
    return {c["row"]["kind"] for c in _current_tasks(ctx)}


def _stage_of_task(t, trials_by_id) -> str:
    kind = t.get("kind")
    if kind == "execute":
        tr = trials_by_id.get(t.get("ref"))
        return "setup" if tr and tr["kind"] == "baseline" else "inner"
    return TASK_STAGE.get(kind, "inner")


def _phase_rows(ctx, s) -> list:
    out = []
    for i, (key, name, desc) in enumerate(PHASES):
        state = _stage_state(ctx, s, i)
        cls = "phase " + ("done" if state == "done" else "doing" if state == "doing" else
                          "pause" if state == "pause" else "")
        label = {"done": "已完成", "doing": "进行中", "pause": "已停止", "todo": "未开始"}[state]
        out.append('<a class="%s" href="stages/%d.html"><span class="n">阶段 %d</span>'
                   '<span class="t">%s</span><span class="s">%s</span><span class="c">%s</span></a>'
                   % (cls, i, i, esc(name), esc(label), esc(_stage_count(ctx, s, key))))
    return out


# ---------------- 交互链 ----------------

# 引擎事件里能当“一次传输”看的种类。状态跳转、候选准入这些内部动作不上链，免得一条实验刷十几行。
CHAIN_EVENT_KINDS = {
    "contract_approved", "survey", "task_issued", "submit_accepted", "submit_rejected", "submit_exception",
    "lease_granted", "scored", "champion_set", "inner_stopped", "card_approved", "card_rejected",
    "verdict", "vault_query", "final_planned", "final_reviewed", "final_verified", "final_abandoned",
    "outer_started", "distilled", "project_complete", "budget_added", "stop_requested", "resumed",
    "delivered_as_is", "task_redo", "stale_trials_rejected", "experience_invalidated", "evaluator_audit",
    "scorer_exception", "harness_waived",
    "round_started", "analyzed", "card_adjusted", "ordered", "deployed", "deploy_failed", "summarized",
    "tracked", "reviewer_stop", "lease_extended",
}

CHAIN_STAGES = ("立项", "立项执行：基线", "内环", "收口", "外环")


def _seconds(a, b):
    if not a or not b:
        return None
    try:
        return int((util.parse_time(b) - util.parse_time(a)).total_seconds())
    except (TypeError, ValueError):
        return None


def _duration(sec) -> str:
    if sec is None:
        return "—"
    if sec < 0:
        sec = 0
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分 %02d 秒" % (sec // 60, sec % 60)
    if sec < 86400:
        return "%d 小时 %02d 分" % (sec // 3600, sec % 3600 // 60)
    return "%d 天 %02d 小时" % (sec // 86400, sec % 86400 // 3600)


def _gap(prev_at, at) -> str:
    sec = _seconds(prev_at, at)
    if sec is None:
        return "—"
    if sec < 60:
        return "+%ds" % sec
    if sec < 3600:
        return "+%dm%02ds" % (sec // 60, sec % 60)
    if sec < 86400:
        return "+%dh%02dm" % (sec // 3600, sec % 3600 // 60)
    return "+%dd%02dh" % (sec // 86400, sec % 86400 // 3600)


def _chain_time(s) -> str:
    s = str(s or "").replace("T", " ")
    return s[5:19] if len(s) >= 19 else s


def _chain_stage_of_task(kind, ref, trials) -> str:
    if kind == "survey":
        return "立项"
    if kind in ("plan_final", "review_final", "execute_final"):
        return "收口"
    if kind == "distill":
        return "外环"
    if kind == "execute":
        return "立项执行：基线" if trials.get(ref) == "baseline" else "内环"
    return "内环"


def _chain_task_output(tasks, task_id) -> str:
    spec = _dict((tasks.get(task_id) or {}).get("spec"))
    return (spec.get("output") or {}).get("path") or ("tasks/%s.json" % task_id)


def _auto_item(kind, d, ref, seq, at, actor, trials, tasks, gens=None, outs=None):
    """把一个引擎事件翻成链上的一行：从谁、到谁、载体、目的、传了什么、结果、落在哪、环节。
    gens 是试次号到方向的对照，outs 按时间找不带试次号的任务落在哪个文件。"""
    task = tasks.get(ref) or {}
    gen = (gens or {}).get(ref) or ""
    fo = "FO（%s）" % gen if gen else "FO"
    tk = task.get("kind")
    if kind == "contract_approved":
        return ("人:" + str(d.get("approver") or actor.split(":", 1)[-1]), "引擎", "命令",
                "批准契约 v%s" % d.get("version"), "contract.yaml + 工具层指纹",
                "契约冻结；口径变了，重算基线" if d.get("rebaseline") else "契约冻结",
                "contract.yaml", "立项")
    if kind == "survey":
        return ("Executor", "引擎", "产出文件", "环境摸底", "env.json（只读）",
                "空闲卡 %s 张，容器 %s" % (d.get("cards_free"), d.get("container")), "env.json", "立项")
    if kind == "task_issued":
        return ("引擎", "主会话", "任务书", "下发任务书",
                "%s · %s%s" % (ref, d.get("role") or "", (" · " + str(d["ref"])) if d.get("ref") else ""),
                "任务书已写到磁盘，等派发", "tasks/%s.json" % ref,
                _chain_stage_of_task(tk or d.get("kind"), d.get("ref"), trials))
    if kind in ("submit_accepted", "submit_rejected"):
        stage = _chain_stage_of_task(d.get("kind"), task.get("ref"), trials)
        if kind == "submit_accepted":
            result = "校验通过，状态往前走"
        else:
            result = "退回（第 %s 次）：%s" % (d.get("attempts"), "；".join(d.get("violations") or [])[:120])
        return ("主会话", "引擎", "命令", "交回执 %s" % ref, "%s · 输出文件" % (d.get("kind") or ""),
                result, _chain_task_output(tasks, ref) if task else ("tasks/%s.json" % ref), stage)
    if kind == "submit_exception":
        return ("主会话", "引擎", "命令", "交回执 %s" % ref, "回执 + 输出文件",
                "引擎异常：%s" % d.get("error"), _chain_task_output(tasks, ref), "内环")
    if kind == "lease_granted":
        return ("引擎", "调度器", "注册表", "发放卡槽", "%s，批准 %s 分钟" % (d.get("slot_id"), d.get("approved_minutes")),
                "试次 %s 可以上机" % ref, "state.db",
                "立项执行：基线" if trials.get(ref) == "baseline" else "内环")
    if kind == "scored":
        why = ("；".join(d.get("reasons") or [])[:100] + "；") if d.get("reasons") else ""
        return ("引擎", "主会话", "注册表", "评分与门禁", "run %s" % d.get("run_id"),
                "%s%s，%s 分钟" % ("可采纳" if d.get("eligible") else "不可采纳", why, d.get("minutes") or "?"),
                "state.db", "立项执行：基线" if trials.get(ref) == "baseline" else "内环")
    if kind == "champion_set":
        return ("引擎", "注册表", "注册表", "定 champion", ref,
                "champion v%s 生效" % d.get("version"), "state.db", "立项")
    if kind == "inner_stopped":
        return ("引擎", "主会话", "注册表", "内环停止", STOP_CN.get(d.get("reason"), (d.get("reason"), ""))[0],
                "进入收口；已发出的上机任务跑完归档", "state.db", "内环")
    if kind in ("card_approved", "card_rejected", "card_adjusted"):
        # 结论经引擎记下；微调意见同时由 Reviewer 经对话房间给到 FO
        lead = {"card_approved": "通过，等 SE 排顺序。依据：", "card_adjusted": "FO 按意见改方案，改完再审。意见：",
                "card_rejected": "这条实验线停掉。理由："}[kind]
        return ("Reviewer", fo if kind == "card_adjusted" else "引擎",
                "对话 + 评审意见" if kind == "card_adjusted" else "产出文件", "评审方案", ref,
                lead + str(d.get("comments")), "trials/%s/review.yaml" % ref, "内环")
    if kind == "verdict":
        return ("Strategist", "引擎", "产出文件", "评估总结", ref,
                "总结%s，%s，归因 %s" % ("—" if d.get("summary_ok") is None else
                                      "合理" if d.get("summary_ok") else "不合理",
                                      "采纳" if d.get("adopt") else "不采纳",
                                      ATTR_CN.get(d.get("attribution"), d.get("attribution"))),
                "trials/%s/verdict.yaml" % ref, "内环")
    if kind == "round_started":
        return ("引擎", "主会话", "任务书", "开新一轮", "第 %s 轮" % d.get("round"),
                "同发 SE 整体分析和各方向的提案任务", "tasks/", "内环")
    if kind == "analyzed":
        return ("Strategist", "引擎", "产出文件", "SE 整体分析", "第 %s 轮" % d.get("round"),
                "后面所有 SE 和 FO 的任务书都带这份报告", str(d.get("path") or ""), "内环")
    if kind == "ordered":
        return ("Strategist", "引擎", "产出文件", "安排实验顺序", "、".join(d.get("order") or []) or "—",
                str(d.get("reason") or ""), outs("order", at) if outs else "tasks/out/", "内环")
    if kind == "deployed":
        return (fo, "Executor", "服务地址", "启动服务", str(d.get("endpoint") or ""),
                "服务起好了，Executor 往这个地址发请求测量", "trials/%s/deploy.yaml" % ref, "内环")
    if kind == "deploy_failed":
        return (fo, "引擎", "产出文件", "启动服务", ref,
                "没起来：%s；释放 %s 分钟" % ("；".join(d.get("errors") or [])[:100], fmt(d.get("minutes"))),
                "trials/%s/deploy.yaml" % ref, "内环")
    if kind == "lease_extended":
        return ("Reviewer", "调度器", "注册表", "续借机时", ref,
                "+%s 分钟，批到 %s 分钟" % (fmt(d.get("minutes")), fmt(d.get("approved_minutes"))), "state.db", "内环")
    if kind == "tracked":
        a = d.get("applied") if isinstance(d.get("applied"), dict) else {}
        act = ("；叫停，释放 %s 分钟" % fmt(a.get("minutes")) if a.get("stopped") else
               "；续借后批到 %s 分钟" % fmt(a.get("approved_minutes")) if a.get("approved_minutes") else "")
        return ("Reviewer", fo, "对话 + 跟踪记录", "进展跟踪（第 %s 次）" % d.get("seq"),
                str({"continue": "继续", "adjust": "微调", "stop": "停止"}.get(d.get("decision"), d.get("decision"))) + act,
                str(d.get("comments") or ""), "trials/%s/track-%s.yaml" % (ref, d.get("seq")), "内环")
    if kind == "reviewer_stop":
        return ("Reviewer", "引擎", "注册表", "叫停实验", ref,
                "%s；释放 %s 分钟" % (d.get("why"), fmt(d.get("minutes"))), "state.db", "内环")
    if kind == "summarized":
        fu = d.get("follow_up") if isinstance(d.get("follow_up"), dict) else {}
        return (fo, "Strategist", "产出文件", "实验总结", ref,
                "%s，%s自提目标，经验 %d 条%s" % (
                    OUTCOME_CN.get(d.get("outcome"), (d.get("outcome"), "dim"))[0],
                    "达到" if d.get("met_target") else "没达到", len(d.get("experiences") or []),
                    ("，续做 " + str(fu.get("trial_id"))) if fu.get("trial_id") else ""),
                "trials/%s/summary.yaml" % ref, "内环")
    if kind == "vault_query":
        n = d.get("n") or 0
        score = (float(d.get("correct") or 0) / n) if n else 0.0
        return ("密封库", "主会话", "命令", "密封评测", "%s（%s）" % (d.get("payload"), ref),
                "答对 %s / %s = %.4f" % (d.get("correct"), n, score), "state.db",
                "立项执行：基线" if trials.get(ref) == "baseline" else "内环")
    if kind == "final_planned":
        return ("Strategist", "引擎", "产出文件", "写组合卡", "、".join(d.get("trial_ids") or []) or "—",
                "组合卡写好，等审", "final/plan.yaml", "收口")
    if kind == "final_reviewed":
        return ("Reviewer", "引擎", "产出文件", "审组合卡", ref,
                "已批准" if d.get("approved") else "打回", "final/review.yaml", "收口")
    if kind == "final_verified":
        return ("Executor", "引擎", "产出文件", "独立终验", ref,
                "通过" if d.get("passed") else "没过：%s" % "；".join(d.get("reasons") or []),
                "final/run.yaml", "收口")
    if kind == "final_abandoned":
        return ("人:" + str(d.get("by") or "?"), "注册表", "命令", "终验作废", ref,
                "回内环重做", "state.db", "收口")
    if kind == "outer_started":
        return ("引擎", "主会话", "注册表", "进入外环", "如实交付" if d.get("as_is") else "正常收口",
                "开始蒸馏", "state.db", "外环")
    if kind == "distilled":
        return ("Distiller", "引擎", "产出文件", "蒸馏经验", "%s 条提案" % d.get("proposals"),
                "提案已写，等人批", "distill/proposals.yaml", "外环")
    if kind == "project_complete":
        return ("引擎", "主会话", "注册表", "项目完成", "如实交付" if d.get("as_is") else "终验通过",
                "交付，等下一个项目", "STATE.md", "外环")
    if kind == "budget_added":
        return (str(actor), "引擎", "命令", "追加机时", "%s 分钟，%s" % (d.get("minutes"), d.get("reason") or "未写原因"),
                "预算账本更新", "state.db", "项目管理")
    if kind == "stop_requested":
        return (str(actor), "引擎", "命令", "叫停内环", d.get("reason") or "未写原因",
                "设了停止请求", "state.db", "内环")
    if kind == "resumed":
        return (str(actor), "引擎", "命令", "回内环", "—", "计数器清零，失败的终验作废", "state.db", "收口")
    if kind == "delivered_as_is":
        return (str(actor), "引擎", "命令", "如实交付", d.get("reason") or "—", "champion 不动，标明未经终验",
                "state.db", "收口")
    if kind == "task_redo":
        return (str(actor), "引擎", "命令", "重发任务", ref, "任务回到已发出", "tasks/%s.json" % ref, "内环")
    if kind == "stale_trials_rejected":
        return ("引擎", "注册表", "注册表", "口径变更作废旧试次", "、".join(d.get("trial_ids") or []),
                "按新基线重提候选", "state.db", "立项")
    if kind == "experience_invalidated":
        return (str(actor), "经验库", "命令", "作废经验", ref, d.get("reason") or "—",
                "experience/entries/%s*.md" % ref, "外环")
    if kind == "evaluator_audit":
        return (str(actor), "引擎", "命令", "评测器审计", "内置攻击清单",
                "通过" if d.get("passed") else "没过：%s" % _detail(d.get("failures")), "state.db", "立项")
    if kind == "scorer_exception":
        return ("引擎", "主会话", "注册表", "评分异常", ref, str(d.get("error"))[:120], "state.db", "内环")
    if kind == "harness_waived":
        return (str(actor), "引擎", "命令", "豁免工具层检查", ref,
                "租约后工具层变过，人批准复用这次测量数据：%s" % (d.get("reason") or "未写原因"),
                "state.db", "立项执行：基线" if trials.get(ref) == "baseline" else "内环")
    return None


def _chain_auto(ctx) -> list:
    trials = {r["trial_id"]: r["kind"] for r in ctx.reg.all("SELECT trial_id, kind FROM trials")}
    gens = {r["trial_id"]: r["generator"] for r in ctx.reg.all("SELECT trial_id, generator FROM trials")}
    tasks = {r["task_id"]: dict(r) for r in ctx.reg.all("SELECT task_id, kind, ref, spec, done_at FROM tasks")}
    done = {}  # 不带试次号的任务（排序、SE 整体分析）：按完成时间找它落在哪个文件
    for t in tasks.values():
        if t.get("done_at"):
            path = (_dict(t.get("spec")).get("output") or {}).get("path")
            if path:
                done.setdefault(t["kind"], []).append((t["done_at"], path))
    for v in done.values():
        v.sort()

    def outs(kind, at):
        return next((p for done_at, p in reversed(done.get(kind, [])) if done_at <= at), "tasks/out/")

    out = []
    for r in ctx.reg.all("SELECT seq, at, actor, kind, ref, detail FROM events ORDER BY seq"):
        if r["kind"] not in CHAIN_EVENT_KINDS:
            continue
        item = _auto_item(r["kind"], _dict(r["detail"]), r["ref"], r["seq"], r["at"], r["actor"], trials, tasks,
                          gens, outs)
        if not item:
            continue
        frm, to, channel, purpose, payload, result, artifact, stage = item
        out.append({"at": r["at"], "time_note": None, "from": frm, "to": to, "channel": channel,
                    "purpose": purpose, "payload": payload, "result": result, "artifact": artifact,
                    "stage": stage, "source": "engine", "order": r["seq"], "event": r["kind"],
                    "ref": r["ref"]})
    return out


DIALOG_PURPOSE = {"open": "开始对话", "join": "进场", "leave": "离场", "question": "提问", "answer": "答复",
                  "note": "记录", "suggestion": "微调建议", "se_report": "下发 SE 分析", "decision": "给结论",
                  "exec_request": "请 Executor 发请求", "exec_result": "Executor 交结果"}


def _chain_dialog(ctx) -> list:
    """对话服务器记下的消息：Reviewer 和 FO 之间的提问、答复、微调建议，Executor 的请求。房间名就是试次号。"""
    trials = {r["trial_id"]: r["kind"] for r in ctx.reg.all("SELECT trial_id, kind FROM trials")}
    out = []
    for room in dialog_mod.list_rooms(ctx.root):
        name = room["room"]
        try:
            msgs = dialog_mod.read_room(ctx.root, name)
        except (OSError, ValueError):
            continue
        for m in msgs:
            if not m.get("at"):
                continue
            kind = m.get("kind")
            out.append({"at": m["at"], "time_note": None, "from": str(m.get("from") or "—"),
                        "to": str(m.get("to") or "房间里所有人"), "channel": "对话服务器",
                        "purpose": DIALOG_PURPOSE.get(kind, kind or "消息"),
                        "payload": (str(m["decision"]) + "：" if m.get("decision") else "") + str(m.get("text") or "")[:200],
                        "result": "", "artifact": "dialog/%s.jsonl" % name,
                        "stage": "立项执行：基线" if name == "baseline" else "内环",
                        "task_id": None, "ref": name if name in trials else None,
                        "source": "dialog", "order": m.get("id") or 0})
    return out


def _chain_items(ctx) -> list:
    items = []
    for r in chain_mod.manual(ctx):
        items.append({"at": r["at"], "time_note": r["time_note"], "from": r["from_who"], "to": r["to_who"],
                      "channel": r["channel"], "purpose": r["purpose"], "payload": r["payload"],
                      "result": r["result"], "artifact": r["artifact"], "stage": r["stage"],
                      "task_id": r["task_id"], "source": "operator", "order": r["seq"]})
    items += _chain_auto(ctx)
    items += _chain_dialog(ctx)

    def key(it):
        try:
            t = util.parse_time(it["at"]).timestamp()
        except (KeyError, TypeError, ValueError):
            t = 0
        return (t, {"engine": 0, "dialog": 1}.get(it["source"], 2), it["order"])

    items.sort(key=key)
    prev = None
    for n, it in enumerate(items, 1):
        it["n"] = n
        it["gap"] = _gap(prev, it.get("at"))
        prev = it.get("at")
    return items


CHAIN_EVENT_STEP = {
    "lease_granted": "上机", "scored": "评分", "verdict": "评估总结", "vault_query": "密封评测",
    "champion_set": "定 champion", "card_approved": "评审方案", "card_rejected": "评审方案",
    "card_adjusted": "评审方案", "ordered": "排序", "deployed": "启动服务", "deploy_failed": "启动服务",
    "summarized": "实验总结", "tracked": "进展跟踪", "reviewer_stop": "叫停", "lease_extended": "续借",
    "final_planned": "组合卡", "final_reviewed": "审组合卡", "final_verified": "终验",
    "survey": "摸底",
}

CHAIN_EVENT_SUBJECT = {
    "contract_approved": "契约", "inner_stopped": "内环停止", "outer_started": "外环",
    "project_complete": "项目完成", "evaluator_audit": "评测器审计", "harness_waived": "工具层豁免",
    "budget_added": "预算", "stop_requested": "叫停", "resumed": "回内环", "delivered_as_is": "如实交付",
    "stale_trials_rejected": "口径变更", "distilled": "蒸馏",
    "round_started": "新一轮", "ordered": "排序", "analyzed": "SE 整体分析",
}


def _chain_subject(it, trials, tasks) -> str:
    """这一条属于哪条实验、哪个任务、哪一步。只写“内环”看不出是哪条消息，所以单列出来。"""
    stage = str(it.get("stage") or "")
    experiment = any(stage == s or stage.startswith(s) for s in ("立项", "立项执行：基线", "内环", "收口", "外环"))
    text = " ".join(str(it.get(k) or "") for k in ("purpose", "payload", "artifact", "result"))
    m = re.search(r"\bk\d{3}\b", text)
    task_id = it.get("task_id") or ((m.group(0) if m else None) if experiment else None)
    task = tasks.get(task_id) if task_id else None
    ref = it.get("ref") or (task.get("ref") if task else None)
    tid = ref if ref in trials else None
    if tid is None and experiment:
        m = re.search(r"\bt\d{3}\b", text)
        if m and m.group(0) in trials:
            tid = m.group(0)
    if tid is None and "基线" in stage:
        tid = next((k for k, v in trials.items() if v["kind"] == "baseline"), None)
    if tid:
        t = trials[tid]
        step = TASK_CN.get(task["kind"], task["kind"]) if task else (
            CHAIN_EVENT_STEP.get(it.get("event")) or (it.get("purpose") if it.get("source") == "dialog" else None))
        out = '<a href="trials/%s.html">%s</a> · %s' % (esc(tid), esc(tid), esc(t["title"]))
        if step:
            out += ' · %s' % esc(step)
        if task_id:
            out += '（<code>%s</code>）' % esc(task_id)
        return out
    if ref and str(ref).startswith("final-"):
        return '终验 <code>%s</code>' % esc(ref)
    if task:
        step = TASK_CN.get(task["kind"], task["kind"])
        tail = (" · " + str(task["ref"])) if task.get("ref") else ""
        return '%s%s（<code>%s</code>）' % (esc(step), esc(tail), esc(task_id))
    if "契约" in text:
        return '<span class="muted">项目级 · 契约</span>'
    if "诊断" in stage:
        if any(w in text for w in ("探测", "验证", "probe")):
            return '<span class="muted">诊断探测 · 无任务书</span>'
        return '<span class="muted">项目级 · 诊断</span>'
    name = CHAIN_EVENT_SUBJECT.get(it.get("event"))
    if name:
        return '<span class="muted">项目级 · %s</span>' % esc(name)
    return '<span class="muted">项目级</span>'


def _chain_time_cell(it) -> str:
    note = it.get("time_note")
    mark = "~" if note and ("推定" in note or "未记录" in note) else ""
    src = {"engine": badge("引擎", "info"), "dialog": badge("对话", "warn")}.get(it["source"], badge("主会话", "acc"))
    out = '<div class="who">%s%s</div>%s' % (esc(mark), esc(_chain_time(it.get("at"))), src)
    if note:
        out += '<div class="note">%s</div>' % esc(note)
    return out


def _chain_page(ctx) -> str:
    s = flow.summary(ctx)
    items = _chain_items(ctx)
    body = [_head(ctx, "交互链", "每一次传输：从谁到谁、传了什么、结果、落在哪", s)]
    if not items:
        body.append('<div class="callout bad"><div class="k">还没有记录</div>'
                    '引擎发出的任务、收回的回执、租约、评分、密封查询会自动出现在这里。'
                    '派发消息、用户答复、子代理进度、叫停子代理、派对话分身用 <code>transmit</code> 记一条。'
                    '<pre><code>python -I engine/cli.py transmit --project %s \\\n'
                    '  --from 主会话 --to Sub-1 --channel 派发消息 --stage 立项 \\\n'
                    '  --purpose "派发摸底任务" --payload "tasks/k001.json" --result "子代理接手" --artifact tasks/k001.json'
                    '</code></pre></div>' % esc(ctx.root))
        return _page(ctx, "交互链", "chain", "".join(body), s)

    auto = sum(1 for x in items if x["source"] == "engine")
    dlg = sum(1 for x in items if x["source"] == "dialog")
    man = len(items) - auto - dlg
    span = _seconds(items[0]["at"], items[-1]["at"])
    body.append('<div class="callout"><div class="k">%d 条交互 · 引擎事件 %d 条 · 对话 %d 条 · 主会话记录 %d 条</div>'
                '首条 %s，末条 %s，跨度 %s。<br>'
                '引擎事件从 <code>state.db</code> 的事件日志自动映射；对话是本地对话服务器记在 <code>dialog/</code> 下的消息；'
                '主会话记录来自 <code>transmit</code> 命令。都只用于展示，不参与评分和门禁。</div>'
                % (len(items), auto, dlg, man, esc(_chain_time(items[0]["at"])),
                   esc(_chain_time(items[-1]["at"])), esc(_duration(span))))

    trials = {r["trial_id"]: dict(r) for r in ctx.reg.all("SELECT trial_id, title, kind FROM trials")}
    tasks = {r["task_id"]: dict(r) for r in ctx.reg.all("SELECT task_id, kind, ref FROM tasks")}
    headers = ["#", "时间", "环节", "对象", "从 → 到", "载体", "目的", "传了什么", "结果", "落在哪"]
    rows = []
    for it in items:
        gap = it["gap"]
        when = _chain_time_cell(it)
        if gap not in ("—", ""):
            when += '<div class="note">距上条 %s</div>' % esc(gap)
        rows.append([
            '<span class="muted">%s</span>' % it["n"],
            when,
            badge(it.get("stage") or "未标注", "dim"),
            _chain_subject(it, trials, tasks),
            '<span class="who">%s → %s</span>' % (esc(it["from"]), esc(it["to"])),
            '<span class="chan">%s</span>' % esc(it["channel"] or "—"),
            '<span class="purpose">%s</span>' % esc(it["purpose"]),
            esc(it["payload"] or "—"),
            esc(it["result"] or "—"),
            ('<code>%s</code>' % esc(it["artifact"])) if it["artifact"] else '<span class="muted">—</span>',
        ])
    body.append(table(headers, rows, cls="chain"))

    body.append('<div class="panel"><h2 class="plain">怎么补记</h2>'
                '<p class="small">引擎看不见的传输用 <code>transmit</code> 记。补历史用 <code>--at</code> 写发生时间，'
                '<code>--time-note 推定</code> 说明时间不是精确记录；批量补记用 <code>--file 链路.json</code>，'
                '<code>key</code> 相同的条目跳过，重跑不会重复。</p>'
                '<p class="small muted">每条尽量带 <code>--task k00N</code>：页面靠它显示属于哪条实验、哪一步'
                '（评审 / 启动服务 / 实验总结）。只写环节看不出是哪条消息。环节按 <code>立项</code>、'
                '<code>立项执行：基线</code>、<code>内环</code>、<code>收口</code>、<code>外环</code> 写；'
                '时间前带 <code>~</code> 的是补记时标了推定的条目。</p></div>')
    body.append('<div class="foot"><a href="index.html">回总览</a>　·　<a href="about.html">系统怎么运转</a>'
                '　·　由 <code>engine/webview.py</code> 从 <code>state.db</code> 生成</div>')
    return _page(ctx, "交互链", "chain", "".join(body), s)


# ---------------- 页面骨架 ----------------

def _nav(ctx, active, s) -> str:
    # 子目录页面（stages/、trials/）里的相对链接要多退一层，否则会解析成
    # stages/stages/1.html 或 trials/stages/1.html
    prefix = "../" if (active.startswith("stage") or active in ("trial", "trials")) else ""
    links = ['<div class="brand">红藤<small>HongTeng</small></div>']
    links.append('<a class="%s" href="%sindex.html">总览</a>' % ("here" if active == "index" else "", prefix))
    links.append('<a class="%s" href="%schain.html">交互链</a>' % ("here" if active == "chain" else "", prefix))
    links.append("<h2>阶段</h2>")
    for i, (key, name, _d) in enumerate(PHASES):
        state = _stage_state(ctx, s, i)
        dot = {"done": "done", "doing": "doing", "pause": "pause"}.get(state, "")
        href = "%sstages/%d.html" % (prefix, i)
        cls = "here" if active == "stage%d" % i else ""
        links.append('<a class="%s" href="%s"><span class="dot %s"></span>%d %s</a>' % (cls, href, dot, i, esc(name)))
    links.append("<h2>说明</h2>")
    links.append('<a class="%s" href="%sabout.html">系统怎么运转</a>' % ("here" if active == "about" else "", prefix))
    links.append('<a href="%strials/index.html">全部试次</a>' % prefix)
    links.append('<div class="nav-note">本页由 engine 从注册表生成，不要手改。<br>项目：%s</div>'
                 % esc(ctx.root))
    return "".join(links)


def _page(ctx, title, active, body, s) -> str:
    toggle = ('<button type="button" class="nav-toggle" aria-label="收起或展开左侧导航" '
              'onclick="document.body.classList.toggle(\'nav-hidden\');'
              'try{localStorage.setItem(\'six-nav\',document.body.classList.contains(\'nav-hidden\')?\'1\':\'0\')}catch(e){}"></button>')
    restore = '<script>try{if(localStorage.getItem("six-nav")==="1")document.body.classList.add("nav-hidden")}catch(e){}</script>'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><style>%s</style></head><body>%s'
            '<div class="layout"><nav>%s%s</nav><main>%s</main></div></body></html>'
            % (esc(title), CSS, restore, toggle, _nav(ctx, active, s), body))


def _head(ctx, title, subtitle, s) -> str:
    ch = _champion(ctx)
    bits = [badge("项目阶段 " + dict((k, n) for k, n, _ in PHASES).get(s.get("phase"), s.get("phase") or "未初始化"), "acc")]
    if s.get("inner_stop"):
        bits.append(badge("内环停止：" + STOP_CN.get(s["inner_stop"], (s["inner_stop"], ""))[0], "bad"))
    if ch and ch["run_id"]:
        bits.append(badge("champion 已过终验", "ok"))
    if isinstance(s.get("sla_missed"), dict) and s["sla_missed"].get("metrics"):
        bits.append(badge("基线 SLA 未达标", "warn"))
    bits.append(badge("契约 v%s" % ctx.contract.get("version", "?"), "dim"))
    return ('<h1>%s</h1><div class="meta">%s</div><div class="muted small">%s</div>'
            % (esc(title), "".join(bits), esc(subtitle)))


# ---------------- 总览 ----------------

def _index(ctx) -> str:
    s = flow.summary(ctx)
    c = ctx.contract
    ch = s["champion"]
    primary = _primary(ctx)
    med = ((ch or {}).get("metrics", {}).get(primary) or {}).get("median")
    base, blo, bhi = _baseline_median(ctx, primary)
    gain = _gain_pct(ctx, primary, med) if med is not None else 0.0
    gain_cls = "good" if gain > 0 else ("bad" if gain < 0 else "")
    budget = s["budget"]
    used_pct = (budget["used_minutes"] / budget["approved_minutes"] * 100.0) if budget["approved_minutes"] else 0.0
    adopt = len(s["adopted"])
    scored = ctx.reg.one("SELECT COUNT(*) AS n FROM trials WHERE kind='normal' AND status IN ('scored','summarized','archived')")["n"]
    adoption = (adopt / scored * 100.0) if scored else 0.0
    no_gain_cap = c["stop"]["no_gain_trials"]
    empty_cap = c["stop"]["empty_rounds"]
    target_txt = "已达标" if (ch and ch.get("targets_met")) else "未达标"

    body = [_head(ctx, "%s · RSI 调优进展" % c["contract_id"],
                  _goal_text(ctx), s)]

    # 第一屏：结论
    body.append(_conclusion_block(ctx, s))

    # 阶段条
    body.append('<h2>走到哪一步</h2>')
    body.append('<div class="phases">%s</div>' % "".join(_phase_rows(ctx, s)))

    sm = s.get("sla_missed")
    if isinstance(sm, dict) and sm.get("metrics"):
        body.append('<div class="callout"><div class="k">基线 SLA 未达标，目标没有让</div>'
                    '工作点取单卡 QPS 最高的并发 %s。%s。基线仍然有效；实验按相对改进和护栏判，'
                    'SLA 在终验验收，没达到就如实交付并写清差距。</div>'
                    % (esc(sm.get("work_point")), esc(_sla_missed_text(sm))))

    # 现在在做什么 + 循环
    body.append('<h2>现在在做什么</h2>')
    body.append('<div class="now"><section class="panel">%s</section><section class="panel">%s</section></div>'
                % (_now_block(ctx, s), _loop_block(ctx, s)))

    # 试次
    body.append('<h2>试次</h2>')
    rows = []
    for x in _trial_rows(ctx):
        t, v, sc = x["t"], x["v"], x["sc"]
        exp = x["expected"]
        rows.append([
            '<a href="trials/%s.html"><code>%s</code></a>' % (esc(t["trial_id"]), esc(t["trial_id"])),
            esc(t["title"]),
            status_badge(t["status"]),
            (badge("采纳", "ok") if v and v["adopt"] else badge("不采纳", "bad")) if v else '<span class="muted">—</span>',
            _outcome_cell(x.get("summ")),
            esc(ATTR_CN.get(v["attribution"], v["attribution"]) if v else "—"),
            fmt(sc["median"]) if sc else "—",
            esc(rng(exp.get("range", [None, None])[0], exp.get("range", [None, None])[1])) if isinstance(exp.get("range"), list) and len(exp.get("range")) == 2 else "—",
            (badge("区间内", "ok") if sc and sc["in_expected"] == 1 else badge("区间外", "warn") if sc and sc["in_expected"] == 0 else '<span class="muted">—</span>'),
        ])
    body.append(table(["试次", "实验", "状态", "裁定", "实验结果", "归因", "主指标实际", "预期区间", "预期对实际"], rows,
                      num_cols=(6,)))

    # 最近事件
    body.append('<h2>最近发生了什么</h2>')
    rows = []
    for r in ctx.reg.all("SELECT seq, at, actor, kind, ref, detail FROM events ORDER BY seq DESC LIMIT 14"):
        rows.append([str(r["seq"]), esc(_short_time(r["at"])), esc(r["actor"]), esc(EVENT_CN.get(r["kind"], r["kind"])),
                     esc(r["ref"] or "—"),
                     '<span class="muted small">%s</span>' % esc(_event_detail(r["kind"], _json(r["detail"])))])
    body.append(table(["#", "时间", "谁", "事件", "对象", "细节"], rows, cls="event"))
    body.append('<p class="small muted"><a href="chain.html">看完整交互链</a>：每条传输的从谁到谁、传了什么、'
                '结果、落在哪，带时间和间隔。引擎事件自动上链；派发、用户答复、叫停子代理、派对话分身由主会话'
                '用 <code>transmit</code> 记。</p>')
    body.append('<div class="foot">页面由 <code>engine/webview.py</code> 从 <code>state.db</code> 生成。'
                '要重新生成：<code>python -I engine/cli.py web --project %s</code></div>' % esc(ctx.root))
    return _page(ctx, "%s · 总览" % c["contract_id"], "index", "".join(body), s)


def _now_block(ctx, s) -> str:
    if s.get("phase") == "done":
        as_is = bool(ctx.reg.meta_get("delivered_as_is"))
        base_tid = (s.get("champion") or {}).get("baseline_trial") or "—"
        if as_is:
            head = "项目结束：终验没过，按如实交付"
            line = ("champion 仍是基线 %s，没有更新；交付的是采纳项的实测收益与差距说明。" % esc(base_tid))
        else:
            head = "项目结束：champion 已通过终验"
            line = "交付的是终验通过的组合版本。"
        return ('<h2 class="plain">%s</h2><p>%s</p>'
                '<p class="small muted">看 <a href="stages/4.html">阶段 4 · 完成</a> 的结论与度量；'
                '下一个项目从发布后的 skill 版本开始。</p>' % (head, line))
    cur = _current_tasks(ctx)
    if cur:
        head = "等一个回执" if len(cur) == 1 else "等 %d 个回执" % len(cur)
        return '<h2 class="plain">%s</h2>%s%s' % (head, "".join(_task_card(ctx, c) for c in cur), _attention(ctx, s))
    if s.get("inner_stop"):
        name, action = STOP_CN.get(s["inner_stop"], (s["inner_stop"], ""))
        return ('<h2 class="plain">内环已停</h2><div class="taskline"><span class="kind">%s</span></div>'
                '<p class="small muted">下一步：%s</p>'
                '<p class="small muted">停止不等于项目结束：收口、终验、蒸馏还会继续。</p>'
                % (esc(name), esc(action)))
    if s.get("stop_requested"):
        r = s["stop_requested"] if isinstance(s["stop_requested"], dict) else {}
        return ('<h2 class="plain">有人叫停</h2><p>%s 在 %s 叫停：%s</p>'
                % (esc(r.get("by", "人")), esc(_short_time(r.get("at"))), esc(r.get("reason", ""))))
    return ('<h2 class="plain">引擎在等</h2><p>没有已发出的任务，也没有停点。重跑一次 '
            '<code>next</code> 看下一步。</p>' + _attention(ctx, s))


def _attention(ctx, s) -> str:
    """主会话此刻要留意的：Reviewer 该跟踪了；对话房间里有人等答复。"""
    notes = []
    due = s.get("track_due_in")
    if due is not None:
        notes.append("Reviewer 该跟踪进展了" + ("：已到点" if due <= 0 else "：离最近的一次还剩 %d 分钟" % due))
    d = s.get("dialog") or {}
    if d.get("need_stand_in"):
        notes.append("对话房间里有人提问还没答：%s。主会话要派 FO 对话分身" % "、".join(d["need_stand_in"]))
    if d.get("exec_pending"):
        notes.append("FO 请 Executor 往端口发请求：%s。主会话要派 Executor" % "、".join(d["exec_pending"]))
    if not notes:
        return ""
    return '<div class="callout warn"><div class="k">主会话要处理</div>%s</div>' % "<br>".join(esc(x) for x in notes)


def _outcome_cell(summ) -> str:
    """实验结果一栏：FO 总结里的三类结果，加一句有没有达到自己提的目标。没总结过就是 —。"""
    if not summ:
        return '<span class="muted">—</span>'
    name, kind = OUTCOME_CN.get(summ.get("outcome"), (summ.get("outcome"), "dim"))
    met = bool(summ.get("met_target"))
    return badge(name, kind) + " " + badge("达到自提目标" if met else "没达到自提目标", "ok" if met else "dim")


def _task_card(ctx, c) -> str:
    """一个在途任务：类型、目标、头几步、输出路径。"""
    spec, row = c["spec"], c["row"]
    kind = row["kind"]
    stage = _stage_of_task(row, {t["trial_id"]: t for t in ctx.reg.all("SELECT trial_id, kind FROM trials")})
    idx = PHASE_KEYS.index(stage)
    obj = spec.get("objective") or ""
    todo = spec.get("todo") or []
    out = spec.get("output") or {}
    lis = "".join("<li>%s</li>" % esc(x) for x in todo[:4])
    more = '<div class="muted small">还有 %d 步，见任务文件。</div>' % (len(todo) - 4) if len(todo) > 4 else ""
    return ('<div class="panel"><div class="taskline"><span class="kind">%s</span>%s%s</div>'
            '<p>%s</p><ul class="small">%s</ul>%s'
            '<div class="kv"><dt>角色</dt><dd>%s</dd><dt>对象</dt><dd>%s</dd>'
            '<dt>输出</dt><dd><code>%s</code></dd><dt>任务号</dt><dd><code>%s</code>（第 %s 次尝试）</dd></div>'
            '<p class="small muted">子代理按 TaskSpec 写文件；Operator 用 <code>submit --task %s</code> 交回执。'
            '校验通过才跳状态。看这个阶段：<a href="stages/%d.html">%s</a></p></div>'
            % (esc(TASK_CN.get(kind, kind)), badge(TASK_ROLE.get(kind, ""), "info"),
               badge("第 %d 次尝试" % (row["attempts"] + 1), "dim"), esc(obj), lis, more,
               esc(TASK_ROLE.get(kind, "—")), esc(row["ref"] or "项目级任务"),
               esc(out.get("path", "—")), esc(row["task_id"]), row["attempts"] + 1, esc(row["task_id"]),
               idx, esc(PHASES[idx][1])))



LOOP_STEPS = [("analyze", "SE 整体分析"), ("propose", "FO 提案"), ("review_card", "Reviewer 评审"),
              ("order", "SE 排序"), ("implement", "FO 实现"), ("deploy", "FO 启动服务"),
              ("execute", "Executor 测量"), ("summarize", "FO 总结"), ("verdict", "SE 评估")]


def _loop_flow(ctx) -> str:
    """内环一圈的流程条。此刻有任务的步点亮，第一个点亮之前的算做过。SE 整体分析和提案同发，点亮只是近似。"""
    curs = _now_kinds(ctx)
    parts, found = [], False
    for k, label in LOOP_STEPS:
        cls = "fs now" if k in curs else ("fs done" if not found else "fs")
        found = found or k in curs
        parts.append('<span class="%s">%s</span><span class="ar">→</span>' % (cls, esc(label)))
    parts.append('<span class="fs">引擎评分、门禁</span><span class="ar">→</span><span class="fs">归档</span>')
    return "".join(parts)


def _loop_block(ctx, s) -> str:
    return ('<h2 class="plain">内环一圈（第 %s 轮）</h2><div class="flow">%s</div>'
            '<p class="small muted">每轮开头 SE 整体分析和各方向 FO 分析并行，报告发给后面所有 SE 和 FO。'
            'FO 的提案带实验卡；Reviewer 评审方案逻辑；SE 排顺序；FO 实现并启动服务，Executor 测量；'
            'FO 对照预期写总结和经验，SE 评估。一个试次归档不挡别的试次，在途的都收尾了才进下一轮。</p>'
            '<p class="small muted">试次并行推进：同时在机器上跑的试次数只受卡槽数限制，在途试次最多 <b>%s</b> 个'
            '（契约 strategy.max_active_trials，没写就是卡槽数的两倍）。'
            'Reviewer 每 30 分钟跟踪一次在跑的实验，机时的续借和叫停由它定。</p>'
            % (esc(s.get("round") or 1), _loop_flow(ctx), esc(flow.max_active(ctx))))


# ---------------- 阶段页 ----------------

STAGE_TEXT = {
    "setup": {
        "what": "把能决定后面所有实验的东西先定死：契约、密封载荷、基线。",
        "why": "口径不定就测，数不可比；评分只读原始文件、由引擎自己算，不采信子代理抄写的数；"
               "没有权威基线，后面每个实验都没有对照。",
        "success": ["契约已由人批准，整份文件和工具层指纹冻结",
                    "契约要求的密封载荷已登记，只登记哈希",
                    "基线试次数据有效性门禁全过，波动范围已出，工作点已选",
                    "SE 审过基线，人确认立项；champion 指针指向基线试次，内环可以开跑"],
        "stop": "契约把 audit 列为必停点时，审计没过停在 audit_required；载荷没登记停在 seal_required。",
    },
    "inner": {
        "what": "每轮 SE 从顶到底看一遍，各方向 FO 接着提实验；一个试次归档不挡别的试次。"
                "引擎管每轮提案上限、租卡、评分、归档；SE、FO、Reviewer、Executor 各做各的技术判断。",
        "why": "事件驱动比固定阶段更密；预期先写死再看数，才分得清理论错还是实践错；"
               "门禁和评分放在 agent 的修改面之外，结论才可信。",
        "success": ["每条试次有方案（带卡）、评审结论、原始样本、门禁结果、实验总结、SE 评估和经验条目",
                    "采纳只发生在主指标超出波动、SLA 不破、精度过、归因清楚时",
                    "达不到停止条件就继续；达到就停内环，进入收口",
                    "每次采纳/不采纳都更新 champion 或 no_gain 计数"],
        "stop": "预算耗尽、墙钟到期、达标、无候选、收益递减、人叫停。单个实验也会停：FO 没思路了、"
                "达到自己提的目标、Reviewer 判定不能继续。",
    },
    "closing": {
        "what": "把内环采纳的单项合成一个组合，过一次独立的终验：工作点、并发 1、消融、全量精度集。",
        "why": "单项收益相加只是上界，组合可能互相抵消；终验要和日常实验隔离，"
               "全量集只在密封区跑，避免对着题面调。",
        "success": ["组合卡只列裁定为采纳的试次，验收门槛在看到结果前冻结",
                    "终验在单槽独占上跑完，评分器逐项判定",
                    "通过则 champion 指针指向组合；不通过则 champion 不动",
                    "终验没过时，人明确选择回内环（resume）或如实交付（deliver）"],
        "stop": "终验没过停在 final_failed，等人决定。",
    },
    "outer": {
        "what": "把项目里跨项目成立的结论蒸馏成 skill 提案：一处有界改动、预期效果、证据。"
                "回放不占卡；发布由人批。",
        "why": "经验不验证就写进 skill，会把一次偶然当成规律；skill 是下一个项目的起点，"
               "改动必须可回放、可撤销、有作用域。",
        "success": ["每条提案有 layer、target、diff、claim、evidence",
                    "回放没有让历史决策变差",
                    "人逐条批准后发布试用版，记录版本号",
                    "项目结束后能追踪被引用条目的实际结果"],
        "stop": "回放完停在 awaiting_human_approval，等人批。",
    },
    "done": {
        "what": "项目结束：记录最终 champion、度量、交付内容，等下一个项目读这版 skill。",
        "why": "一个项目的结束是下一个项目的输入；度量用来判断这套工作流本身有没有变好。",
        "success": ["phase 到 done，事件日志有 project_complete",
                    "champion 有明确状态：终验通过，或如实交付标明未经终验",
                    "提案有明确状态：已发布试用版、已撤销或待迁移评测",
                    "交接材料能让人不读聊天记录接手"],
        "stop": "无。等人开下一个项目。",
    },
}


def _stage_page(ctx, i) -> str:
    s = flow.summary(ctx)
    key, name, desc = PHASES[i]
    txt = STAGE_TEXT[key]
    body = [_head(ctx, "阶段 %d · %s" % (i, name), desc, s)]

    # 先给进展与结果，再解释这个阶段怎么运转
    if key == "setup":
        body.append(_stage_setup(ctx, s))
    elif key == "inner":
        body.append(_stage_inner(ctx, s))
    elif key == "closing":
        body.append(_stage_closing(ctx, s))
    elif key == "outer":
        body.append(_stage_outer(ctx, s))
    else:
        body.append(_stage_done(ctx, s))

    body.append('<h2>这个阶段怎么运转</h2>')
    body.append('<div class="callout"><div class="k">在干什么</div>%s</div>' % esc(txt["what"]))
    body.append('<div class="two"><section class="panel"><h2 class="plain">为什么这样做</h2><p>%s</p></section>'
                '<section class="panel"><h2 class="plain">什么算成功</h2><ul>%s</ul></section></div>'
                % (esc(txt["why"]), "".join("<li>%s</li>" % esc(x) for x in txt["success"])))
    body.append('<div class="callout why"><div class="k">什么时候停 / 交给谁</div>%s</div>' % esc(txt["stop"]))
    body.append(_stage_tasks(ctx, key, s))
    body.append('<div class="foot"><a href="../index.html">回总览</a>　·　'
                '<a href="../about.html">系统怎么运转</a></div>')
    return _page(ctx, "阶段 %d · %s" % (i, name), "stage%d" % i, "".join(body), s)


def _fmt_metric(m, v) -> str:
    if v is None:
        return "—"
    if m == "qps_per_card":
        return "%.6f" % float(v)
    if m in ("ttft_ms", "tpot_ms"):
        return "%.2f" % float(v)
    if m == "throughput_tok_s":
        return "%.1f" % float(v)
    return "%.4g" % float(v)


def _stage_baseline(ctx, s) -> str:
    """阶段 0 的核心产出是基线：性能数要在这里直接给出，不藏在试次页里。"""
    reg = ctx.reg
    ch = _champion(ctx)
    out = ['<h3>基线</h3>']
    rows = []
    for t in reg.all("SELECT * FROM trials WHERE kind='baseline' ORDER BY rowid"):
        rows.append(['<a href="../trials/%s.html"><code>%s</code></a>' % (esc(t["trial_id"]), esc(t["trial_id"])),
                     status_badge(t["status"]),
                     badge("当前基线", "ok") if ch and ch["baseline_trial"] == t["trial_id"] else "",
                     esc(_short_time(t["created_at"]))])
    out.append(table(["试次", "状态", "指针", "建立时间"], rows))
    champ = s.get("champion") or {}
    met = champ.get("metrics") or {}
    if met:
        labels = {"qps_per_card": "单卡 QPS", "ttft_ms": "TTFT ms", "tpot_ms": "TPOT ms",
                  "throughput_tok_s": "输出吞吐 tok/s", "mtp_pct": "MTP 接受率 %"}
        sla = (ctx.contract.get("goal") or {}).get("sla") or {}
        rows = []
        for m in ("qps_per_card", "ttft_ms", "tpot_ms", "throughput_tok_s"):
            v = met.get(m)
            if not v:
                continue
            lim = sla.get(m)
            rows.append([esc(labels.get(m, m)), _fmt_metric(m, v.get("median")),
                         "%s 到 %s" % (_fmt_metric(m, v.get("lo")), _fmt_metric(m, v.get("hi"))),
                         ("SLA %s" % _fmt_metric(m, lim)) if lim is not None else "—"])
        out.append('<div class="panel"><h2 class="plain">基线性能（工作点并发 %s，中位与波动带）</h2>%s</div>'
                   % (esc(s.get("work_point") or "—"),
                      table(["指标", "工作点中位", "波动范围", "SLA"], rows)))
    else:
        out.append('<p class="small muted">基线还没评分，性能数待出。</p>')
    if ch:
        out.append('<p class="small muted">champion v%s，工作点并发 %s。基线归档后，内环才有对照。</p>'
                   % (esc(ch["version"]), esc(s.get("work_point") or "—")))
    sm = s.get("sla_missed")
    if isinstance(sm, dict) and sm.get("metrics"):
        out.append('<div class="callout"><div class="k">基线 SLA 未达标</div>%s。'
                   '工作点取单卡 QPS 最高的并发 %s，基线判为有效；SLA 在终验验收。</div>'
                   % (esc(_sla_missed_text(sm)), esc(sm.get("work_point"))))
    return "".join(out)


def _stage_setup(ctx, s) -> str:
    reg = ctx.reg
    out = ['<h2>当前进展</h2>']
    out.append(_stage_baseline(ctx, s))
    env = reg.meta_get("survey")
    if isinstance(env, dict):
        rows = [[esc(k), esc(_show(env.get(k)))] for k in ("cards_total", "cards_free", "memory_used_gb", "container",
                                                    "versions", "occupied", "numa", "slots_available") if k in env]
        out.append('<div class="two"><section class="panel"><h2 class="plain">环境摸底（Executor 只读）</h2>%s</section>'
                   '<section class="panel"><h2 class="plain">契约</h2>%s</section></div>'
                   % (table(["项", "值"], rows), _contract_panel(ctx)))
    else:
        out.append('<div class="callout bad"><div class="k">环境摸底</div>还没有记录。Executor 先只读查环境，不安装、不改文件。</div>')
        out.append(_contract_panel(ctx))

    audits = [dict(r) for r in reg.all("SELECT * FROM audits ORDER BY id DESC LIMIT 5")]
    rows = [[str(a["id"]), badge("通过", "ok") if a["passed"] else badge("没过", "bad"),
             esc(_detail(_json(a["failures"]))), esc(a["actor"]), esc(_short_time(a["at"]))] for a in audits]
    out.append('<h3>评测器审计</h3>')
    out.append(table(["#", "结果", "拦不下的攻击", "执行人", "时间"], rows))
    if not audits:
        out.append('<p class="small muted">还没有审计记录。<code>audit</code> 是改过 engine 之后的自测：'
                   '按内置标准契约把作弊用例逐条注入，看评分器和门禁拦不拦。'
                   '默认不是上机的前提；契约把 audit 列为必停点时，必须先有一条通过的记录。</p>')

    sealed = _sealed_payloads(ctx)
    need = ctx.contract.get("sealed_payloads") or []
    rows = []
    for n in need:
        r = sealed.get(n)
        rows.append([esc(n), badge("已登记", "ok") if r else badge("缺", "bad"),
                     esc(r.get("sha256", "")[:12] if r else "—"), esc(r.get("n") if r else "—")])
    out.append('<h3>密封载荷</h3>')
    out.append(table(["载荷", "状态", "哈希前缀", "题数"], rows))
    return "".join(out)


def _contract_panel(ctx) -> str:
    c = ctx.contract
    rows = [
        ["contract_id", esc(c.get("contract_id"))],
        ["版本", esc(c.get("version"))],
        ["批准人 / 时间", "%s · %s" % (esc(c.get("approved_by") or "—"), esc(_short_time(ctx.reg.meta_get("approved_at") or "")))],
        ["契约哈希", "<code>%s</code>" % esc((ctx.reg.meta_get("contract_sha256") or "")[:16] + "…")],
        ["目标", esc(_goal_text(ctx))],
        ["自治等级", esc((c.get("autonomy") or {}).get("level", "—"))],
        ["必停点", esc("、".join((c.get("autonomy") or {}).get("mandatory_stops") or []))],
        ["优化边界", esc("、".join(k for k, v in (c.get("boundary") or {}).items() if v))],
    ]
    return table(["项", "值"], rows)


def _stage_inner(ctx, s) -> str:
    reg = ctx.reg
    out = ['<h2>当前进展</h2>']
    cand = reg.all("SELECT status, COUNT(*) AS n FROM candidates GROUP BY status")
    cand_cn = "，".join("%s %s" % (CAND_STATUS.get(r["status"], (r["status"], ""))[0], r["n"]) for r in cand) or "—"
    trials = reg.all("SELECT status, COUNT(*) AS n FROM trials WHERE kind='normal' GROUP BY status")
    trial_cn = "，".join("%s %s" % (TRIAL_STATUS.get(r["status"], (r["status"], ""))[0], r["n"]) for r in trials) or "—"
    total_cand = sum(r["n"] for r in cand) if cand else 0
    total_trial = sum(r["n"] for r in trials) if trials else 0
    out.append('<p class="lead">候选 %s 条（%s）；普通试次 %s 个（%s）；采纳 %s 个。</p>'
               % (total_cand, esc(cand_cn), total_trial, esc(trial_cn), len(s.get("adopted") or [])))
    rnd = s.get("round") or 1
    handed = [g for g, r in (s.get("proposed") or {}).items() if r == rnd]
    out.append('<p class="lead">现在是第 %s 轮。本轮已交提案的 FO：%s。每个 FO 每轮最多 %s 个实验，必须是同一个方向。</p>'
               % (esc(rnd), esc("、".join(handed) or "还没有"), MAX_PROPOSALS_PER_ROUND))

    out.append('<div class="panel"><h2 class="plain">内环一圈</h2><div class="flow">%s</div>'
               '<p class="small muted">实验卡随提案一起交，交上来就冻结；Reviewer 评审方案逻辑，可以通过、给微调意见或拒绝，'
               '微调最多 %d 次；SE 给通过的实验排顺序，FO 按需申请机时；FO 实现并启动服务，Executor 测量；'
               '门禁没过标无效，不判收益；实验总结必须带经验条目，SE 评估总结合不合理、经验收不收；'
               '评估只能收窄机器判定，不能放宽。</p></div>' % (_loop_flow(ctx), MAX_ADJUSTS))
    out.append(_experiment_summaries(ctx, "../"))
    out.append(_se_analysis_block(ctx, s))
    out.append('<details class="pool"><summary>候选池：%s 条（点开看机制、参数、预期与否决原因）</summary>' % total_cand)
    out.append('<h3>候选池</h3>')
    trial_rows = {r["trial_id"]: dict(r) for r in reg.all("SELECT trial_id, status, candidate_id FROM trials")}
    cand_trial = {v["candidate_id"]: v for v in trial_rows.values() if v["candidate_id"]}
    rows = []
    for x in reg.all("SELECT * FROM candidates ORDER BY rowid"):
        exp = _dict(x["expected"])
        primary = _primary(ctx)
        e = exp.get(primary) or {}
        r = e.get("range") if isinstance(e.get("range"), list) else [None, None]
        tr = cand_trial.get(x["candidate_id"])
        id_cell = '<code>%s</code>' % esc(x["candidate_id"])
        trial_cell = '<span class="muted">—</span>'
        if tr:
            id_cell = '<a href="../trials/%s.html"><code>%s</code></a>' % (esc(tr["trial_id"]), esc(x["candidate_id"]))
            trial_cell = '<a href="../trials/%s.html"><code>%s</code></a> %s' % (
                esc(tr["trial_id"]), esc(tr["trial_id"]), status_badge(tr["status"]))
        rows.append([id_cell, esc(x["generator"]), esc(x["title"]),
                     '<code>%s</code><br><span class="muted small">%s</span>'
                     % (esc(x["mechanism_key"]), esc(x["params_key"])),
                     badge(*CAND_STATUS.get(x["status"], (x["status"], "dim"))),
                     esc(x["cost_tier"]), esc(rng(r[0] if len(r) == 2 else None, r[1] if len(r) == 2 else None)),
                     trial_cell,
                     '<span class="muted small">%s</span>' % esc("；".join(_list(x["reject_reason"])) or "—")])
    out.append(table(["编号", "来源", "题目", "机制 / 参数", "状态", "代价", "主指标预期", "试次", "否决原因"], rows))

    out.append('</details>')
    out.append('<h3>试次</h3>')
    rows = []
    for x in _trial_rows(ctx):
        t, v, sc = x["t"], x["v"], x["sc"]
        if t["kind"] != "normal":
            continue
        rows.append(['<a href="../trials/%s.html"><code>%s</code></a>' % (esc(t["trial_id"]), esc(t["trial_id"])),
                     esc(t["title"]), status_badge(t["status"]),
                     (badge("采纳", "ok") if v["adopt"] else badge("不采纳", "bad")) if v else '<span class="muted">—</span>',
                     esc(ATTR_CN.get(v["attribution"], v["attribution"]) if v else "—"),
                     fmt(sc["median"]) if sc else "—",
                     (badge("区间内", "ok") if sc["in_expected"] == 1 else badge("区间外", "warn")) if sc and sc["in_expected"] is not None else "—"])
    out.append(table(["试次", "实验", "状态", "裁定", "归因", "主指标", "预期"], rows, num_cols=(5,)))
    return "".join(out)


def _stage_closing(ctx, s) -> str:
    reg = ctx.reg
    out = [_conclusion_block(ctx, s)]

    def fin_rows(f):
        plan = _dict(f["plan"])
        rev = _dict(f["review"])
        res = _dict(f["result"])
        return [str(f["id"]), badge(f["status"], {"passed": "ok", "failed": "bad", "approved": "warn",
                                                  "planned": "info", "abandoned": "dim"}.get(f["status"], "dim")),
                esc("、".join(plan.get("trial_ids") or []) or "—"),
                esc("已批准" if rev.get("approved") else ("打回" if rev else "—")),
                esc("、".join(res.get("reasons") or []) or ("通过" if f["status"] == "passed" else "—")),
                esc(_short_time(f["created_at"]))]

    allf = [dict(f) for f in reg.all("SELECT * FROM finals ORDER BY id")]
    cols = ["终验", "状态", "组合来自", "审卡", "结果 / 没过原因", "建立时间"]
    if allf:
        out.append(table(cols, [fin_rows(allf[-1])]))
        if len(allf) > 1:
            out.append('<details class="pool"><summary>历史终验 %d 次（点开看）</summary>' % (len(allf) - 1))
            out.append(table(cols, [fin_rows(f) for f in allf[:-1]]))
            out.append('</details>')

    adopted = [r["trial_id"] for r in reg.all("SELECT trial_id FROM adopted ORDER BY rowid")]
    rows = []
    for tid in adopted:
        t = reg.one("SELECT * FROM trials WHERE trial_id=?", tid)
        v = reg.one("SELECT attribution FROM verdicts WHERE trial_id=?", tid)
        rows.append(['<a href="../trials/%s.html"><code>%s</code></a>' % (esc(tid), esc(tid)),
                     esc(t["title"] if t else ""), esc(ATTR_CN.get(v["attribution"], v["attribution"]) if v else "")])
    out.append('<h3>可进入组合的试次</h3>')
    out.append(table(["试次", "实验", "归因"], rows))

    ch = _champion(ctx)
    if ch:
        out.append('<div class="callout good"><div class="k">champion</div>版本 %s，基线 %s，组合 %s。%s</div>'
                   % (esc(ch["version"]), esc(ch["baseline_trial"]),
                      esc("、".join(_list(ch["trial_ids"])) or "无"),
                      esc("已通过终验。" if ch["run_id"] else "尚未通过终验。")))
    fin = reg.one("SELECT status FROM finals ORDER BY id DESC LIMIT 1")
    if fin and fin["status"] == "failed":
        out.append('<div class="callout bad"><div class="k">终验没过</div>champion 不动。'
                   '人跑 <code>resume --approver 名字</code> 回内环重做，或 <code>deliver --approver 名字</code> 如实交付。</div>')
    return "".join(out)


def _stage_outer(ctx, s) -> str:
    out = ['<h2>当前进展</h2>']

    # 先给 skill 提案：人最关心这次会改 skill 的哪几处
    props = [p for p in proposals_mod.load_all(ctx) if p.get("project") == ctx.contract["contract_id"]]
    rows = []
    for p in props:
        claim = _dict(p.get("claim"))
        rows.append(['<code>%s</code>' % esc(p["proposal_id"]), esc(p["layer"]), esc(p["target"]),
                     esc(p["change"]), badge(*PROP_STATUS.get(p["status"], (p["status"], "dim"))),
                     esc("%s %s" % (claim.get("metric", ""), claim.get("expected", ""))),
                     esc(p.get("version") or "—"), esc(p.get("approved_by") or "—")])
    out.append('<h3>skill 提案</h3>')
    out.append(table(["编号", "层", "目标", "改法", "状态", "声称效果", "发布版本", "批准人"], rows))
    out.append('<p class="small muted">提案与发布记录都是文件：<code>experience/proposals/*.md</code>、'
               '<code>experience/releases.md</code>，直接进 git。本轮蒸馏由 Operator 直接派 Distiller，'
               '7 条在 <code>distill/proposals_r2.yaml</code>，未登记为提案。</p>')

    out.append('<h3 id="exp">经验条目</h3>')
    out.append('<p class="small muted">FO 在每个实验的总结里写经验，SE 评估时逐条判收不收。'
               '收下的留在这里；外环再决定哪些蒸馏成 skill 提案，由人批。</p>')
    rows = []
    for x in exp_mod.load_entries(ctx):
        st = x.get("stats") or {}
        origin = x.get("origin") if isinstance(x.get("origin"), dict) else {}
        src = origin.get("trial")
        rows.append(['<code>%s</code>' % esc(x["experience_id"]), esc(x["kind"]), esc(x["statement"]),
                     badge(*EXP_STATUS.get(x.get("status"), (x.get("status"), "dim"))),
                     '<a href="../trials/%s.html"><code>%s</code></a>' % (esc(src), esc(src)) if src else "—",
                     '<span class="small">%s</span>' % esc(x.get("note") or "—"),
                     esc(st.get("retrieved", 0)), esc("%s / %s" % (st.get("positive", 0), st.get("negative", 0))),
                     esc("共享库" if x.get("source") == "library" else "本项目")])
    out.append(table(["编号", "类型", "结论", "状态", "来自哪个实验", "SE 的意见", "被检索", "引用正/负", "来源"], rows))

    out.append('<div class="panel"><h2 class="plain">外环一段路</h2><div class="flow">'
               '<span class="fs">项目经验</span><span class="ar">→</span><span class="fs">蒸馏</span>'
               '<span class="ar">→</span><span class="fs">回放（不占卡）</span><span class="ar">→</span>'
               '<span class="fs">迁移评测（下一个项目）</span><span class="ar">→</span>'
               '<span class="fs">人批发布</span><span class="ar">→</span><span class="fs">追踪引用结果</span></div>'
               '<p class="small muted">回放只证明没把已知决策弄坏；有没有用由下一个项目回答。'
               'L3（评分器、门禁、注册表、密封库）不在自改进范围里。</p></div>')
    return "".join(out)


def _stage_done(ctx, s) -> str:
    out = [_conclusion_block(ctx, s)]
    as_is = bool(ctx.reg.meta_get("delivered_as_is"))
    if as_is:
        out.append('<div class="callout bad"><div class="k">交付状态</div>'
                   '终验没过，按如实交付：champion 没有更新，交付的是采纳项本身的实测收益和差距说明，'
                   '不是已验收的优化版本。</div>')
    out.append('<h3>项目度量</h3>')
    rows = [[esc(k), esc(v)] for k, v in metrics_mod.compute(ctx).items()]
    out.append(table(["度量", "值"], rows))
    out.append('<div class="panel"><h2 class="plain">下一步</h2>'
               '<p>先处理本轮暴露的主因：c32 的 TTFT 首波聚合吞吐与 TPOT 的通信/发射开销。'
               '这两条不解决，换别的参数候选也过不了验收；处理后再开新一轮并在终验前锁死机时与精度顺序。</p>'
               '<p class="small muted">新项目从 <code>contract.yaml</code> 开始，读的是发布后的 skill 版本。</p></div>')
    return "".join(out)


def _stage_tasks(ctx, key, s) -> str:
    trials = {t["trial_id"]: t for t in ctx.reg.all("SELECT trial_id, kind FROM trials")}
    rows = []
    for t in _task_rows(ctx):
        if _stage_of_task(t, trials) != key:
            continue
        rows.append(['<code>%s</code>' % esc(t["task_id"]), esc(TASK_CN.get(t["kind"], t["kind"])),
                     esc(TASK_ROLE.get(t["kind"], "")), esc(t["ref"] or "—"),
                     badge(*TASK_STATUS.get(t["status"], (t["status"], "dim"))),
                     esc(t["attempts"]), esc(_short_time(t["issued_at"])), esc(_short_time(t["done_at"]))])
    return '<h2>本阶段的任务</h2>' + table(["任务", "类型", "角色", "对象", "状态", "尝试", "发出", "完成"], rows)


# ---------------- 试次页 ----------------

def _reject_why(ctx, tid) -> str:
    """收口时引擎把还排队的试次判 rejected，原因写在 transition 事件的 detail.why 里。"""
    r = ctx.reg.one("SELECT detail FROM events WHERE kind='transition' AND ref=? AND detail LIKE '%rejected%' "
                    "ORDER BY seq DESC LIMIT 1", tid)
    d = _dict(r["detail"]) if r else {}
    inner = d.get("detail") if isinstance(d.get("detail"), dict) else {}
    return str(inner.get("why") or d.get("why") or "")



def _first_sentence(text, limit=140) -> str:
    """一段话的第一句，太长就截断。"""
    t = str(text or "").strip()
    if not t:
        return ""
    first = re.split("[。\n]", t, 1)[0]
    return (first[:limit] + "…") if len(first) > limit else first + "。"


def _md(text) -> str:
    """把 Markdown 报告翻成 HTML。只认标题、列表、表格、代码块和段落，够看 SE 的分析报告和 FO 的分析。"""
    out, para, lines, i = [], [], str(text or "").splitlines(), 0

    def flush():
        if para:
            out.append("<p>%s</p>" % "<br>".join(para))
            del para[:]

    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            flush()
            buf = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            out.append("<pre><code>%s</code></pre>" % esc("\n".join(buf)))
        elif re.match(r"#{1,6}\s", ln):
            flush()
            lvl = min(len(ln) - len(ln.lstrip("#")) + 1, 5)
            out.append("<h%d>%s</h%d>" % (lvl, esc(ln.lstrip("#").strip()), lvl))
        elif ln.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]):
            flush()
            cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
            head = cells(ln)
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([esc(c) for c in cells(lines[i])])
                i += 1
            out.append(table(head, rows))
            continue
        elif re.match(r"\s*([-*+]|\d+[.)])\s+", ln):
            flush()
            items = []
            while i < len(lines) and re.match(r"\s*([-*+]|\d+[.)])\s+", lines[i]):
                items.append("<li>%s</li>" % esc(re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", lines[i])))
                i += 1
            out.append("<ul>%s</ul>" % "".join(items))
            continue
        elif not ln.strip():
            flush()
        else:
            para.append(esc(ln.strip()))
        i += 1
    flush()
    return '<div class="md">%s</div>' % "".join(out)


def _plain_stop(ctx, t) -> str:
    """没走到总结的实验，用一句人话说停在哪儿、为什么。有数据的试次返回空。"""
    review = _dict(t["review"]) if "review" in t.keys() else {}
    if t["status"] == "rejected" and review.get("decision") == "reject":
        return "Reviewer 拒绝了实验方案：" + str(review.get("comments") or "")
    for kind, lead in (("reviewer_stop", "Reviewer 叫停："), ("deploy_failed", "服务没启动成功：")):
        r = ctx.reg.one("SELECT detail FROM events WHERE kind=? AND ref=? ORDER BY seq DESC LIMIT 1", kind, t["trial_id"])
        if r:
            d = _dict(r["detail"])
            return lead + str(d.get("why") or "；".join(str(x) for x in _list(d.get("errors"))) or "")[:300]
    why = "；".join(_list(t["close_reason"])) or _reject_why(ctx, t["trial_id"])
    if why and "steps：" not in why:
        return why
    return {"planned": "方案在评审、修改、排序中，还没上机", "queued": "按评审意见改方案中，还没上机",
            "prepared": "实现完成，等卡槽", "deferred": "等卡槽", "leased": "拿到卡槽，FO 在启动服务",
            "deployed": "服务已启动，等 Executor 测量", "running": "Executor 正在测量",
            "scored": "已评分，等 FO 写总结"}.get(t["status"], "")


def _exp_tag(ctx, eid) -> str:
    """一条经验的编号加状态：待 SE 评、已入库、SE 不收。"""
    r = exp_mod.get(ctx, eid) if isinstance(eid, str) else None
    if not r:
        return '<span class="muted small">已不在库里</span>'
    name, kind = EXP_STATUS.get(r.get("status"), (r.get("status"), "dim"))
    return '<span class="badge b-%s" title="%s">%s · %s</span>' % (kind, esc(r.get("statement")), esc(eid), esc(name))


def _review_block(ctx, t) -> str:
    """评审结论和 Reviewer 的跟踪记录，按时间排。都没发生过就不出这一块。"""
    tid = t["trial_id"]
    items = []
    names = {"card_approved": ("评审通过", "ok"), "card_adjusted": ("评审微调", "warn"),
             "card_rejected": ("评审拒绝", "bad")}
    for n, r in enumerate(ctx.reg.all(
            "SELECT kind, detail, at FROM events WHERE kind IN ('card_approved','card_rejected','card_adjusted')"
            " AND ref=? ORDER BY seq", tid)):
        d = _dict(r["detail"])
        note = "第 %s 次微调，FO 改完方案再审" % d.get("adjusts") if r["kind"] == "card_adjusted" else ""
        items.append((r["at"], 0, n, ["评审方案", badge(*names[r["kind"]]), note, str(d.get("comments") or "")]))
    for x in ctx.reg.all("SELECT * FROM tracks WHERE trial_id=? ORDER BY seq", tid):
        a = _dict(x["applied"])
        if a.get("stopped"):
            act = "叫停实验，释放 %s 分钟" % fmt(a.get("minutes"))
        elif a.get("approved_minutes"):
            act = "续借 %s 分钟，现在批到 %s 分钟" % (fmt(x["extend_minutes"]), fmt(a["approved_minutes"]))
        elif x["decision"] == "adjust":
            act = "微调建议经对话房间交给 FO"
        else:
            act = ""
        name, kind = {"continue": ("继续", "ok"), "adjust": ("微调", "warn"), "stop": ("停止", "bad")}.get(
            x["decision"], (x["decision"], "dim"))
        items.append((x["at"], 1, x["seq"], ["进展跟踪 %s" % x["seq"], badge(name, kind), act, str(x["comments"] or "")]))
    if not items:
        return ""
    rows = [[esc(_short_time(a)), esc(row[0]), row[1], esc(row[2]), '<span class="small">%s</span>' % esc(row[3])]
            for a, _, _, row in sorted(items, key=lambda z: z[:3])]
    return ('<h2>评审与跟踪</h2>' + table(["时间", "环节", "结论", "执行", "意见"], rows)
            + '<p class="small muted">Reviewer 看方案逻辑和进展方向，不对参数。'
              '微调意见经对话房间给到正在跑的 FO，不打断它的进展。</p>')


def _summary_block(ctx, t, summ) -> str:
    """FO 的实验总结：三类结果里属于哪类、为什么和预期一致或不一致。"""
    if not summ:
        return ""
    name, kind = OUTCOME_CN.get(summ.get("outcome"), (summ.get("outcome"), "dim"))
    met = bool(summ.get("met_target"))
    rows = [["结果", badge(name, kind)],
            ["达到自己提的目标", badge("达到", "ok") if met else badge("没达到", "dim")],
            ["这条实验线", "到此为止" if not summ.get("continue_flag") else "没做完，带了续做提案"]]
    fu = _dict(summ.get("follow_up"))
    if fu.get("trial_id"):
        rows.append(["续做的实验", '<a href="%s.html"><code>%s</code></a>' % (esc(fu["trial_id"]), esc(fu["trial_id"]))])
    rows.append(["结论", esc(summ.get("narrative"))])
    rows.append(["证据", esc("；".join(str(x) for x in _list(summ.get("evidence"))))])
    return ('<h2>实验总结（FO 写）</h2><div class="panel">%s</div>' % table(["项", "内容"], rows)
            + '<h3>为什么和预期一致或不一致</h3>%s' % _md(summ.get("analysis"))
            + '<p class="small muted">作者 %s　·　%s</p>' % (esc(summ.get("authored_by")), esc(_short_time(summ.get("created_at")))))


def _experience_block(ctx, t, summ, v) -> str:
    """这个实验总结出的经验：FO 写的每条 SE 都要判收不收；SE 自己补的直接入库。"""
    fo_ids = _list((summ or {}).get("experiences"))
    vd = dict(v) if v else {}
    se_ids = [x for x in _list(vd.get("experiences")) if x not in fo_ids]
    if not fo_ids and not se_ids:
        return ""
    rows = []
    for who, ids in (("FO", fo_ids), ("SE", se_ids)):
        for e in ids:
            if isinstance(e, dict):
                rows.append([who, '<code>%s</code>' % esc(e.get("experience_id") or "—"), esc(e.get("kind")),
                             esc(e.get("statement")), badge(*EXP_STATUS.get(e.get("status"), ("待审", "warn"))), ""])
                continue
            r = exp_mod.get(ctx, e) if isinstance(e, str) else None
            if not r:
                rows.append([who, '<code>%s</code>' % esc(e), "—", "已不在库里", "", ""])
                continue
            rows.append([who, '<code>%s</code>' % esc(e), esc(r.get("kind")), esc(r.get("statement")),
                         badge(*EXP_STATUS.get(r.get("status"), (r.get("status"), "dim"))),
                         '<span class="small">%s</span>' % esc(r.get("note") or "")])
    return ('<h2>这个实验总结的经验</h2>' + table(["谁写的", "编号", "类型", "结论", "状态", "SE 的意见"], rows)
            + '<p class="small muted">FO 写的经验先待审，SE 评估总结时逐条判收不收；'
              '收下的进项目经验库，外环再决定要不要蒸馏成 skill 提案。</p>')


def _dialog_block(ctx, t) -> str:
    """这个试次的对话房间：评审提问、FO 答复、微调建议、Executor 请求。只读记录文件。"""
    try:
        msgs = dialog_mod.read_room(ctx.root, t["trial_id"])
    except OSError:
        msgs = []
    if not msgs:
        return ""
    rows = [[esc(_chain_time(m.get("at"))), esc(m.get("from")), esc(m.get("to") or "房间里所有人"),
             badge(*DIALOG_KIND.get(m.get("kind"), (m.get("kind"), "dim"))), esc(m.get("text") or "")] for m in msgs]
    return ('<details class="pool"><summary>这个试次的对话（%d 条）：评审提问、FO 答复、微调建议、Executor 请求</summary>%s</details>'
            % (len(msgs), table(["时间", "谁", "给谁", "类型", "内容"], rows)))


def _dir_cell(t) -> str:
    """试次的方向：一轮里同一个 FO 的提案必须是同一个方向。"""
    d = t["direction"] if "direction" in t.keys() else None
    return '<span class="small" title="%s">%s</span>' % (esc(d or ""), esc(d.split("：")[0] if d else "—"))


def _experiment_summaries(ctx, prefix) -> str:
    """内环页的实验总结表：每个实验一行。有总结的看结果、理由、SE 评估和经验；没总结的写停在哪儿、为什么。"""
    rows = []
    for x in _trial_rows(ctx):
        t, v, summ = x["t"], x["v"], x["summ"]
        if t["kind"] != "normal":
            continue
        link = '<a href="%s%s.html"><code>%s</code></a>' % (prefix, esc(t["trial_id"]), esc(t["trial_id"]))
        if not summ:
            rows.append([link, _dir_cell(t), esc(t["title"]), status_badge(t["status"]),
                         '<span class="muted small">%s</span>' % esc(_plain_stop(ctx, t) or "还没有总结"),
                         "", "", '<span class="muted">—</span>'])
            continue
        if v:
            ok = v["summary_ok"]
            se = ((badge("总结合理", "ok") if ok else badge("总结不合理", "bad")) + " · " if ok is not None else "") + (
                badge("采纳", "ok") if v["adopt"] else badge("不采纳", "bad"))
        else:
            se = '<span class="muted">等 SE 评估</span>'
        exps = " ".join(_exp_tag(ctx, e) for e in _list(summ.get("experiences")) if isinstance(e, str))
        rows.append([link, _dir_cell(t), esc(t["title"]), status_badge(t["status"]), _outcome_cell(summ),
                     '<span class="small">%s</span>' % esc(_first_sentence(summ.get("narrative"))), se,
                     exps or '<span class="muted">—</span>'])
    return ('<h3>实验总结</h3>' + table(["试次", "本轮方向", "实验", "状态", "实验结果", "FO 的结论", "SE 评估", "总结出的经验"], rows)
            + '<p class="small muted">结果分三类：符合预期、有提升但没到预期、没效果或更差。三类都要写总结和经验，'
              '由 SE 评估合不合理。点试次号看完整总结、评审与跟踪记录、对话。</p>')


def _se_analysis_block(ctx, s) -> str:
    """每轮的 SE 整体分析报告。最近一轮展开着，往前的折叠。"""
    out = []
    for rnd in range(int(s.get("round_analyzed") or 0), 0, -1):
        try:
            text = (ctx.root / ("reports/SE整体分析_r%d.md" % rnd)).read_text(encoding="utf-8")
        except OSError:
            continue
        head = next((ln.lstrip("#").strip() for ln in text.splitlines() if ln.strip()), "")
        out.append('<details class="pool"%s><summary>SE 整体分析 · 第 %d 轮：%s</summary>%s</details>'
                   % (" open" if not out else "", rnd, esc(head), _md(text)))  # 最近一轮展开着
    if not out:
        return ""
    return ('<h3>SE 整体分析</h3><p class="small muted">每轮开头 SE 从顶到底看一遍：时间花在哪、资源利用率、'
            'prof 里的算子达成率、空泡、通算重叠。报告发给后面所有 SE 和 FO，在跑的 FO 经对话房间收到。</p>'
            + "".join(out))


def _trial_conclusion(ctx, t, v, run, scores, el, card=None, summ=None) -> str:
    """试次页第一屏：结果是什么、为什么、SE 评估、涨了多少、差在哪、精度掉没掉。"""
    v = dict(v) if v else None
    el = dict(el) if el else None
    summ = dict(summ) if summ else None

    def sc(m):
        return next((r for r in scores if r["scope"] == "work_point" and r["metric"] == m), None)

    rows = []
    if summ:
        rows.append(["实验结果", _outcome_cell(summ)])
        first = _first_sentence(summ.get("narrative"))
        if first:
            rows.append(["FO 的结论", esc(first)])
    if v:
        auth = ATTR_CN.get(v["attribution"], v["attribution"])
        rows.append(["裁定", (badge("采纳", "ok") if v["adopt"] else badge("不采纳", "bad")) + " · " + esc(auth)])
        if v.get("summary_ok") is not None:
            rows.append(["SE 评估总结", badge("总结合理", "ok") if v["summary_ok"] else badge("总结不合理", "bad")])
        nar = (v.get("narrative") or "").strip()
        first = nar.split("。")[0] if nar else ""
        if len(first) > 160:
            first = first[:160] + "…"
        elif first:
            first += "。"
        if first:
            rows.append(["SE 的评价", esc(first)])
    else:
        txt = {"rejected": "实验停了，没走到总结", "closed": "实验关闭，没走到总结",
               "invalid": "实验无效，没走到总结", "planned": "方案已交，等评审、排序、实现",
               "queued": "按评审意见改方案中", "prepared": "实现完成，等卡槽", "deferred": "等卡槽",
               "leased": "拿到卡槽，FO 在启动服务", "deployed": "服务已启动，等 Executor 测量",
               "running": "Executor 测量中", "scored": "已评分，等 FO 写总结",
               "summarized": "FO 已总结，等 SE 评估"}.get(t["status"], "还没有总结")
        rows.append(["现在到哪", '<span class="muted">%s</span>' % esc(txt)])
    parts = []
    for m, label in (("qps_per_card", "单卡 QPS"), ("ttft_ms", "TTFT ms"), ("tpot_ms", "TPOT ms")):
        r = sc(m)
        if not r:
            continue
        b = _baseline_median(ctx, m)[0]
        parts.append("%s %s（基线 %s）" % (label, _fmt_metric(m, r["median"]), _fmt_metric(m, b)))
    if parts:
        rows.append(["工作点", esc("；".join(parts))])
    acc = _accuracy_line(ctx, run, _latest_run(ctx, (card or {}).get("compare_to") or ""))
    if acc != "—":
        rows.append(["精度", esc(acc)])
    reasons = _list(el.get("reasons")) if el else []
    plain = "" if v else _plain_stop(ctx, t)
    if v and el:
        rows.append(["机器判定", "通过" if el.get("eligible") else
                     ("未通过：%s" % "；".join(reasons[:2]) if reasons else "未通过")])
    elif reasons or plain:
        rows.append(["为什么没有数据", esc(_no_data_reason(t, run, plain))])
    html = '<div class="panel"><h2 class="plain">这个试次说明了什么</h2>%s</div>' % table(["项", "结果"], rows)
    if reasons and (not v or not el.get("eligible")):
        html += ('<details class="pool"><summary>引擎校验原文（排查用）</summary>'
                 '<p class="small muted">%s</p></details>' % esc("；".join(reasons)))
    return html


def _no_data_reason(t, run, plain="") -> str:
    if plain:
        return plain
    if t["status"] == "rejected":
        return "实验方案被拒绝，未上机"
    if run and (not run.get("steps") or not run.get("npu_minutes")):
        return "上机后在起服务/测量前停止，没有形成有效轮次；引擎按无效重测，次数用尽后关闭"
    return "没有可用的测量数据"


def _trial_page(ctx, t) -> str:
    s = flow.summary(ctx)
    tid = t["trial_id"]
    primary = _primary(ctx)
    card = _dict(t["card"])
    cand = ctx.reg.one("SELECT * FROM candidates WHERE candidate_id=?", t["candidate_id"])
    v = ctx.reg.one("SELECT * FROM verdicts WHERE trial_id=?", tid)
    runs = [dict(r) for r in ctx.reg.all("SELECT * FROM runs WHERE trial_id=? ORDER BY rowid", tid)]
    run = runs[-1] if runs else None
    scores = [dict(r) for r in ctx.reg.all(
        "SELECT * FROM scores WHERE trial_id=? AND run_id=? ORDER BY scope, metric", tid, run["run_id"] if run else "")]
    gates = [dict(r) for r in ctx.reg.all("SELECT * FROM gate_results WHERE trial_id=? AND run_id=? ORDER BY rowid",
                                          tid, run["run_id"] if run else "")]
    el = ctx.reg.one("SELECT * FROM eligibility WHERE trial_id=? ORDER BY rowid DESC LIMIT 1", tid)

    body = ['<h1>%s <code>%s</code></h1>' % (esc(t["title"]), esc(tid)),
            '<div class="meta">%s%s%s</div>' % (status_badge(t["status"]),
                                                badge("采纳" if v and v["adopt"] else "不采纳",
                                                      "ok" if v and v["adopt"] else "bad") if v else "",
                                                badge("改数值" if t["numerics_changed"] else "不改数值", "dim")),
            '<p class="small muted">方向 %s　·　实验来源 %s　·　第 %s 轮　·　对照 %s　·　创建 %s%s%s</p>'
            % (esc(t["direction"] or "—"), esc(t["generator"]), esc(t["round"] or "—"), esc(card.get("compare_to") or "—"),
               esc(_short_time(t["created_at"])),
               "　·　续做自 " + '<a href="%s.html"><code>%s</code></a>' % (esc(t["parent_trial"]), esc(t["parent_trial"]))
               if t["parent_trial"] else "",
               ("　·　续做的实验 " + "、".join('<a href="%s.html"><code>%s</code></a>' % (esc(r["trial_id"]), esc(r["trial_id"]))
                                              for r in ctx.reg.all(
                                                  "SELECT trial_id FROM trials WHERE parent_trial=? ORDER BY rowid", tid)))
               if ctx.reg.one("SELECT 1 AS n FROM trials WHERE parent_trial=? LIMIT 1", tid) else "")]

    summ = ctx.reg.one("SELECT * FROM summaries WHERE trial_id=?", tid)
    summ = dict(summ) if summ else None
    body.append(_trial_conclusion(ctx, t, v, run, scores, el, card, summ))
    body.append(_review_block(ctx, t))
    body.append(_summary_block(ctx, t, summ))
    body.append(_dialog_block(ctx, t))

    close_why = "；".join(_list(t["close_reason"])) if t["close_reason"] else _reject_why(ctx, tid)
    if close_why and not v and "steps：" not in close_why and not _plain_stop(ctx, t):
        body.append('<div class="callout bad"><div class="k">试次关闭原因</div>%s</div>' % esc(close_why))

    if cand:
        body.append('<div class="panel"><h2 class="plain">候选提案</h2>%s</div>' % table(["项", "值"], [
            ["编号", '<code>%s</code>' % esc(cand["candidate_id"])],
            ["状态", badge(*CAND_STATUS.get(cand["status"], (cand["status"], "dim")))],
            ["来源 / 题目", "%s　·　%s" % (esc(cand["generator"]), esc(cand["title"]))],
            ["机制 / 参数", '<code>%s</code>　<code>%s</code>' % (esc(cand["mechanism_key"]), esc(cand["params_key"]))],
            ["假设", esc("、".join(_list(cand["assumption_keys"])) or "—")],
            ["置信 / 代价 / 预计机时", "%s / %s / %s 分钟" % (
                esc(cand["confidence"]), esc(cand["cost_tier"]), esc(cand["budget_npu_minutes"]))],
            ["改动", esc(_detail(_dict(cand["changes"])))],
            ["否决原因", esc("；".join(_list(cand["reject_reason"])) or "—")],
        ]))
        exp = _dict(cand["expected"])
        exp_rows = []
        for m, e in exp.items():
            if not isinstance(e, dict):
                continue
            r = e.get("range") if isinstance(e.get("range"), list) else []
            exp_rows.append([esc(m), esc(rng(r[0] if len(r) == 2 else None, r[1] if len(r) == 2 else None)),
                             esc(fmt(e.get("upper"))), esc(e.get("basis"))])
        if exp_rows:
            body.append('<h3>提案时的预期</h3>')
            body.append(table(["指标", "预期区间", "上界", "推导依据"], exp_rows))

    if len(runs) > 1:
        body.append('<h2>尝试历史（%d 次）</h2>' % len(runs))
        rows = []
        for i, r in enumerate(runs, 1):
            gs = [dict(x) for x in ctx.reg.all(
                "SELECT gate, ok, detail FROM gate_results WHERE trial_id=? AND run_id=? ORDER BY rowid", tid, r["run_id"])]
            bad = [g for g in gs if not g["ok"]]
            elr = ctx.reg.one("SELECT eligible, reasons FROM eligibility WHERE trial_id=? AND run_id=?", tid, r["run_id"])
            conds = _dict(r["body"]).get("conditions") or []
            nrounds = sum(len(c.get("rounds") or []) for c in conds if isinstance(c, dict))
            why = ("；".join(_list(elr["reasons"])[:2]) if elr
                   else ("；".join(str(g["detail"]) for g in bad[:2]) or "—"))
            rows.append([
                str(i),
                '<code>%s</code>%s' % (esc(r["run_id"]), ' <span class="muted small">当前</span>'
                                       if (run and r["run_id"] == run["run_id"]) else ""),
                esc(_short_time(r["start"])), esc(r["slot_id"]), fmt(r["npu_minutes"]),
                "%d 条件 / %d 轮" % (len(conds), nrounds),
                badge("通过", "ok") if not bad else badge("%d 项不过" % len(bad), "bad"),
                (badge("可采纳", "ok") if elr["eligible"] else badge("不可采纳", "bad")) if elr else '<span class="muted">—</span>',
                '<span class="muted small">%s</span>' % esc(why),
            ])
        body.append(table(["#", "run", "开始", "卡槽", "机时", "条件/轮次", "门禁", "机器判定", "首条原因"],
                          rows, num_cols=(4,)))

    theory = card.get("theory") if isinstance(card.get("theory"), dict) else {}
    if theory:
        body.append('<div class="panel"><h2 class="plain">为什么做这个实验</h2>'
                    '<div class="kv"><dt>做什么</dt><dd>%s</dd><dt>为什么更快</dt><dd>%s</dd>'
                    '<dt>要回答的问题</dt><dd>%s</dd><dt>假设</dt><dd>%s</dd></div></div>'
                    % (esc(theory.get("what")), esc(theory.get("why_faster")),
                       esc(theory.get("question")), esc(theory.get("hypothesis"))))

    expd = card.get("expected") if isinstance(card.get("expected"), dict) else {}
    rows = []
    cand_exp = _dict(cand["expected"]) if cand else {}
    for m, e in expd.items():
        if not isinstance(e, dict):
            continue
        r = e.get("range") if isinstance(e.get("range"), list) else []
        base_v = e.get("baseline")
        if base_v is None and isinstance(cand_exp.get(m), dict):
            base_v = cand_exp[m].get("baseline")
        rows.append([esc(m), esc(rng(r[0] if len(r) == 2 else None, r[1] if len(r) == 2 else None)),
                     esc(fmt(e.get("upper"))), esc(fmt(base_v)), esc(e.get("basis"))])
    body.append('<h2>预期：在看到数据之前定死</h2>')
    body.append(table(["指标", "预期区间", "上界", "基线", "推导依据"], rows))
    if card.get("mechanism_holds_if") or card.get("mechanism_fails_if"):
        body.append('<div class="two"><section class="panel"><h2 class="plain">机制成立时应看到</h2>%s</section>'
                    '<section class="panel"><h2 class="plain">机制不成立时应看到</h2>%s</section></div>'
                    % (esc(card.get("mechanism_holds_if") or "—"), esc(card.get("mechanism_fails_if") or "—")))

    body.append('<h2>预期对实际</h2>')
    wp_rows, other_rows = [], []

    def score_row(sc):
        cls = "ok" if sc["in_expected"] == 1 else ("warn" if sc["in_expected"] == 0 else "dim")
        wp = sc["scope"] == "work_point"
        return [esc(sc["scope"]), esc(sc["metric"]), fmt(sc["median"]), esc(rng(sc["lo"], sc["hi"])),
                ("%+.1f%%" % sc["vs_champion"]) if sc["vs_champion"] is not None else "—",
                fmt(sc["gain"]),
                fmt(sc["calib"]),
                badge("区间内" if sc["in_expected"] == 1 else "区间外", cls) if sc["in_expected"] is not None else "—",
                (badge("已确认" if sc["confirmed"] else "未确认", "ok" if sc["confirmed"] else "dim")
                 if wp and sc["confirmed"] is not None else "—"),
                (badge("回退", "bad") if sc["regressed"] else "—") if wp else "—"]

    for sc in scores:
        (wp_rows if sc["scope"] == "work_point" else other_rows).append(score_row(sc))
    body.append(table(["条件", "指标", "中位数", "波动范围", "对 champion（%）", "增益（原指标）", "校准比", "预期", "确认", "非回归"],
                      wp_rows, num_cols=(2, 3, 4, 5, 6)))
    if other_rows:
        body.append('<details><summary>其余并发点（%d 行，只用于看曲线，不进正式比较）</summary><div>%s</div></details>'
                    % (len(other_rows), table(["条件", "指标", "中位数", "波动范围", "对 champion（%）", "增益（原指标）",
                                               "校准比", "预期", "确认", "非回归"], other_rows,
                                              num_cols=(2, 3, 4, 5, 6))))

    if el:
        reasons = _list(el["reasons"])
        body.append('<h2>机器判定</h2>')
        body.append('<div class="callout %s"><div class="k">%s</div>%s</div>'
                    % ("good" if el["eligible"] else "bad", "数据有效、可以采纳" if el["eligible"] else "不可采纳",
                       esc("；".join(reasons) or "所有门禁和验收项都过")))
        acc = _list(el["acceptance"])
        if acc:
            rows = [[str(i + 1), esc(a.get("note")), badge("通过" if a.get("ok") else "不过", "ok" if a.get("ok") else "bad")]
                    for i, a in enumerate(acc)]
            body.append(table(["#", "验收项", "结果"], rows))

    rows = [[esc(g["gate"]), badge("通过", "ok") if g["ok"] else badge("不过", "bad"), esc(g["detail"])] for g in gates]
    body.append('<h3>数据有效性门禁</h3>')
    body.append(table(["门禁", "结果", "说明"], rows))

    if v:
        body.append('<h2>SE 评估</h2>')
        body.append('<div class="panel"><div class="kv"><dt>总结合理</dt><dd>%s</dd><dt>归因</dt><dd>%s</dd>'
                    '<dt>采纳</dt><dd>%s</dd><dt>证据</dt><dd>%s</dd><dt>SE</dt><dd>%s · %s</dd></div>'
                    '<p>%s</p></div>'
                    % (badge("合理", "ok") if v["summary_ok"] else badge("不合理", "bad") if v["summary_ok"] is not None else "—",
                       esc(ATTR_CN.get(v["attribution"], v["attribution"])),
                       badge("是", "ok") if v["adopt"] else badge("否", "bad"),
                       esc("、".join(_list(v["evidence"])) or "—"),
                       esc(v["reviewed_by"] or "—"), esc(_short_time(v["reviewed_at"])), esc(v["narrative"] or "")))
    body.append(_experience_block(ctx, t, summ, v))

    cited = _list(t["cited_experiences"])
    if cited:
        rows = []
        for eid in cited:
            r = exp_mod.get(ctx, eid)
            rows.append(['<code>%s</code>' % esc(eid), esc(r["statement"] if r else "已不在库里")])
        body.append('<h3>被这个试次引用的经验</h3>')
        body.append(table(["编号", "结论"], rows))

    if run:
        steps = _list(run["steps"])
        body_run = _dict(run["body"])
        body.append('<h2>运行记录（最新一次）</h2>')
        body.append('<div class="kv"><dt>卡槽</dt><dd>%s</dd><dt>容器</dt><dd>%s</dd>'
                    '<dt>机时</dt><dd>%s 分钟</dd><dt>开始 / 结束</dt><dd>%s → %s</dd>'
                    '<dt>精度</dt><dd>%s</dd></div>'
                    % (esc(run["slot_id"]), esc(run["container"]), fmt(run["npu_minutes"]),
                       esc(_short_time(run["start"])), esc(_short_time(run["end"])),
                       esc(_detail(jload(run["accuracy"])) or "—")))
        if steps:
            tags = []
            for x in steps:
                name = x.get("name") if isinstance(x, dict) else x
                ok = x.get("ok", True) if isinstance(x, dict) else True
                tags.append(badge(name, "ok" if ok else "bad"))
            body.append('<div class="tag-row">%s</div>' % "".join(tags))
        rows = []
        for cond in (body_run.get("conditions") or []):
            rounds = cond.get("rounds") or []
            rows.append([esc(cond.get("condition")), esc(cond.get("kind")), str(len(rounds)),
                         esc(",".join(str(r.get("excluded")) for r in rounds if r.get("excluded")) or "—")])
        body.append(table(["条件", "角色", "轮次", "剔除"], rows))

    body.append('<div class="foot"><a href="../index.html">回总览</a>　·　<a href="../stages/1.html">内环</a></div>')
    return _page(ctx, "%s · %s" % (tid, t["title"]), "trial", "".join(body), s)


def _trial_index(ctx) -> str:
    s = flow.summary(ctx)
    rows = []
    for x in _trial_rows(ctx):
        t, v, sc = x["t"], x["v"], x["sc"]
        rows.append(['<a href="%s.html"><code>%s</code></a>' % (esc(t["trial_id"]), esc(t["trial_id"])),
                     esc(t["title"]), status_badge(t["status"]),
                     badge("基线" if t["kind"] == "baseline" else "实验", "info"),
                     (badge("采纳", "ok") if v["adopt"] else badge("不采纳", "bad")) if v else '<span class="muted">—</span>',
                     _outcome_cell(x.get("summ")),
                     fmt(sc["median"]) if sc else "—"])
    body = ['<h1>全部试次</h1><div class="meta">%s 条记录，点开看卡、预期、门禁和裁定。</div>' % len(rows),
            table(["试次", "实验", "状态", "类型", "裁定", "实验结果", "主指标"], rows, num_cols=(6,)),
            '<div class="foot"><a href="../index.html">回总览</a></div>']
    return _page(ctx, "全部试次", "trials", "".join(body), s)


# ---------------- 系统说明 ----------------

ROLE_COLOR = {
    "人": "#96651a", "Operator": "#276f9f", "Executor": "#1a8a64", "Strategist": "#b02a44",
    "Reviewer": "#a63f74", "FO": "#5b48a8", "各方向": "#5b48a8",
    "Distiller": "#8a6a1f", "引擎": "#7e6d70", "下个项目": "#7e6d70",
}


def _role_color(role) -> str:
    for name, color in ROLE_COLOR.items():
        if role.startswith(name):
            return color
    return "#8b98a5"


def _about_flow_svg() -> str:
    """从零开始的一张流程图：每个方块第二行是这一步的角色，标出谁批、哪里会回环。"""
    def box(x, y, w, h, label, role, stroke="#e6cfc9"):
        cx = x + w // 2
        return ('<rect x="%d" y="%d" width="%d" height="%d" rx="7" fill="#fdf6f4" stroke="%s"/>'
                '<text x="%d" y="%d" fill="#2b2426" font-size="12" text-anchor="middle">%s</text>'
                '<text x="%d" y="%d" fill="%s" font-size="9.5" text-anchor="middle">%s</text>'
                % (x, y, w, h, stroke, cx, y + 19, label,
                   cx, y + 35, _role_color(role), role))

    def arrow(x1, y1, x2, y2):
        return ('<path d="M%d %d L%d %d" stroke="#c09a95" stroke-width="1.4" fill="none"'
                ' marker-end="url(#ah)"/>' % (x1, y1, x2, y2))

    def poly(points):
        d = " ".join(("M" if i == 0 else "L") + "%d %d" % p for i, p in enumerate(points))
        return ('<path d="%s" stroke="#c09a95" stroke-width="1.4" fill="none" marker-end="url(#ah)"/>' % d)

    def txt(x, y, s, color="#8c7b7e", size=12, anchor="start"):
        return ('<text x="%d" y="%d" fill="%s" font-size="%d" text-anchor="%s">%s</text>'
                % (x, y, color, size, anchor, s))

    def row(items, y, w, h, xs):
        out = []
        for i, ((lab, role), xs0) in enumerate(zip(items, xs)):
            out.append(box(xs0, y, w, h, lab, role))
            if i:
                out.append(arrow(xs0 - 14, y + h // 2, xs0 - 2, y + h // 2))
        return "".join(out)

    xs = [30 + i * 128 for i in range(7)]  # 一行最多七个方块
    parts = ['<svg viewBox="0 0 1000 680" role="img" aria-label="一个项目的流程图，每一步标了角色">',
             '<defs><marker id="ah" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" '
             'orient="auto"><path d="M0 0 L8 4 L0 8 z" fill="#c09a95"/></marker></defs>',
             '<rect x="0" y="0" width="1000" height="680" fill="#ffffff"/>']

    # 阶段 0 · 立项
    parts.append(txt(30, 22, "阶段 0 · 立项：基线经 SE 审批、人确认后才进内环"))
    parts.append(row([("摸底", "Executor"), ("契约起草", "Strategist"), ("人批契约", "人"), ("密封载荷", "人"),
                      ("采基线", "Executor"), ("SE 审批基线", "Strategist"), ("人确认立项", "人")], 32, 112, 46, xs))
    parts.append(poly([(xs[5] + 56, 78), (xs[5] + 56, 96), (xs[4] + 56, 96), (xs[4] + 56, 79)]))
    parts.append(txt(30, 114, "SE 要补测试场景：只提启动参数、环境变量、测试条件的变更，由人定；口径改了就重采", size=11))

    # 阶段 1 · 内环
    parts.append(txt(30, 146, "阶段 1 · 内环：next 驱动；一个试次归档不挡别的试次，在途的都收尾才进下一轮"))
    r1 = [("SE 整体分析", "Strategist"), ("各方向分析", "各方向 FO"), ("提案 + 实验卡", "FO"),
          ("评审方案", "Reviewer"), ("SE 排顺序", "Strategist")]
    for (label, role), x in zip(r1, xs):
        parts.append(box(x, 156, 112, 46, label, role))
    parts.append(txt(xs[0] + 120, 184, "∥", size=15, anchor="middle"))  # 两份分析并行
    for x in xs[2:5]:
        parts.append(arrow(x - 14, 179, x - 2, 179))
    parts.append(box(670, 156, 240, 46, "跟踪进展，管机时", "Reviewer · 每 30 分钟"))
    parts.append(poly([(xs[4] + 56, 202), (xs[4] + 56, 220), (xs[0] + 56, 220), (xs[0] + 56, 251)]))
    parts.append(poly([(790, 202), (790, 236), (xs[1] + 56, 236), (xs[1] + 56, 251)]))
    parts.append(row([("实现", "FO"), ("启动服务", "FO"), ("发请求测量", "Executor"), ("评分门禁", "引擎"),
                      ("实验总结", "FO"), ("SE 评估", "Strategist"), ("归档", "引擎")], 252, 112, 46, xs))
    parts.append(poly([(xs[6] + 56, 298), (xs[6] + 56, 318), (22, 318), (22, 179), (29, 179)]))
    parts.append(txt(30, 340, "归档后进下一轮：SE 再做一轮整体分析，各方向 FO 接着提；到停止条件进收口", size=11))
    parts.append(txt(30, 358, "评审和跟踪可经本地对话服务器（MCP）和 FO 对话，微调建议直接给到正在跑的 FO", size=11))

    # 阶段 2 · 收口
    parts.append(txt(30, 388, "阶段 2 · 收口：独立终验"))
    parts.append(row([("组合卡", "Strategist"), ("审组合卡", "Reviewer"), ("终验", "Executor"), ("判定", "引擎")],
                     398, 104, 46, [30 + i * 118 for i in range(4)]))
    parts.append(box(502, 398, 140, 46, "通过：champion", "引擎", stroke="#1a8a64"))
    parts.append(arrow(490, 421, 501, 421))
    parts.append(box(502, 496, 140, 46, "没过：resume 回内环", "人", stroke="#d6453d"))
    parts.append(poly([(436, 444), (436, 519), (502, 519)]))
    parts.append(box(654, 496, 150, 46, "或 deliver 如实交付", "人"))
    parts.append(arrow(642, 519, 654, 519))
    parts.append(txt(502, 560, "resume 由人跑；deliver 把差距写清后交付", size=11))
    parts.append(poly([(572, 444), (572, 474), (10, 474), (10, 603), (30, 603)]))

    # 阶段 3 · 外环
    parts.append(txt(30, 573, "阶段 3 · 外环：蒸馏与人批"))
    parts.append(row([("蒸馏", "Distiller"), ("人批提案", "人"), ("发布试用版", "人"), ("下个项目迁移评测", "下个项目")],
                     585, 104, 46, [30 + i * 118 for i in range(4)]))
    parts.append(txt(30, 663, "阶段 4 · 完成：项目关闭；下一个项目读发布后的 skill，迁移评测在外环做", color="#1a8a64"))
    parts.append('</svg>')
    return "".join(parts)


def _about(ctx) -> str:
    s = flow.summary(ctx) if ctx.reg.meta_get("phase") else {"phase": None}
    c = ctx.contract
    body = ['<h1>这套系统怎么运转</h1>',
            '<div class="meta">一句话：控制流在代码里，技术判断在 agent 里，批准在人手里。</div>',
            '<div class="callout"><div class="k">先记住这个分工</div>'
            '引擎（<code>engine/</code>）决定下一步做什么、能不能通过、算多少分；'
            '子代理只写被要求的那份文件；人只批契约、批预算、批发布、叫停。'
            '三者之间不靠聊天记录传递状态，靠注册表和文件。</div>']

    body.append('<h2>一次循环，只有四个动作</h2>')
    body.append('<div class="panel"><div class="flow">'
                '<span class="fs now">Operator 跑 next</span><span class="ar">→</span>'
                '<span class="fs">拿到 TaskSpec 或停点</span><span class="ar">→</span>'
                '<span class="fs">派子代理，写输出文件</span><span class="ar">→</span>'
                '<span class="fs">Operator 跑 submit</span><span class="ar">→</span>'
                '<span class="fs">引擎校验、跳状态、评分</span></div>'
                '<pre><code>python -I engine/cli.py next   --project &lt;项目&gt;   # 下一步做什么\n'
                'python -I engine/cli.py submit --project &lt;项目&gt; --task k003\n'
                'python -I engine/cli.py status --project &lt;项目&gt;   # 看阶段、预算、champion\n'
                'python -I engine/cli.py verify --project &lt;项目&gt;   # 事件链和工具层指纹</code></pre>'
                '<p class="small muted">每条命令幂等。任何一步停机，重跑同一条命令从当前状态继续，不从聊天记录恢复。'
                '编排器不调模型、不启动 agent；它只发任务、收回执。</p></div>')

    body.append('<h2>交互链怎么记</h2>')
    body.append('<div class="panel">'
                '<p>引擎自己看得见的传输从事件日志自动上链：任务下发、回执、租约、评分、密封查询、契约批准、'
                '内环停止、终验。引擎看不见的由主会话用 <code>transmit</code> 记一条：用户答复、派发消息、'
                '子代理返回的进度、叫停子代理、派对话分身。两条来源在 <a href="chain.html">交互链</a> 上按时间合并。</p>'
                '<pre><code>python -I engine/cli.py transmit --project &lt;项目&gt; \\\n'
                '  --from 主会话 --to Sub-4 --channel 派发消息 --stage 内环 \\\n'
                '  --purpose "派发 k002" --payload "任务书 + 口径" --result "子代理接手" \\\n'
                '  --artifact tasks/k002.json</code></pre>'
                '<p class="small muted">补记用 <code>--at 2026-12-05T02:25:00+08:00 --time-note 推定</code>。'
                '批量补记用 <code>--file 链路.json</code>；<code>key</code> 相同的条目跳过，重跑不会重复。'
                '环节按 <code>立项</code>、<code>立项执行：基线</code>、<code>内环</code>、<code>收口</code>、'
                '<code>外环</code> 写，页面按它分段。</p>'
                '<p class="small muted">交互链只用于展示和交接，不参与评分、门禁和记账。引擎的判断只读原始样本和注册表。</p>'
                '<p class="small muted">Reviewer 和 FO 之间的对话走本地对话服务器：主会话在后台跑 '
                '<code>cli.py dialog</code>，子代理经 MCP（<code>hongteng-dialog</code>）往试次房间写消息。'
                '记录在项目目录 <code>dialog/</code> 下，试次页和交互链都能看到。'
                '引擎不连服务器，只读这些记录来提示主会话该派谁。</p>'
                '</div>')

    body.append('<h2>从零开始：一个项目怎么用</h2>')
    body.append('<div class="flowmap">%s</div>' % _about_flow_svg())
    body.append('<p class="small muted">方块第二行、每条开头的标签都是这一步的角色。'
                '标「人」的是停点：Operator 拿到明确答复才代跑。</p>')
    steps = [
        (badge("Operator", "info") + badge("Strategist", "acc") + badge("人", "warn"),
         "起项目，起草 <code>contract.yaml</code>。",
         "Operator 建项目目录；契约由 Strategist 按需求起草，人不写契约、只改要求。最少要有目标、指标、负载口径、"
         "边界、精度、预算、停止条件、卡槽。"),
        (badge("人", "warn") + badge("Operator 代跑", "info"),
         "批契约。",
         "<code>approve-contract --approver 名字</code>。批准后整份文件和工具层指纹冻结。"),
        (badge("Executor", "ok"),
         "拿第一步。",
         "<code>next</code> 先给环境摸底。Executor 写 <code>env.json</code>，Operator 再 <code>submit --task k001</code>。"),
        (badge("Operator 代跑", "info"),
         "（可选）跑评测器审计。",
         "<code>audit --approver 名字</code>。按内置标准契约跑作弊用例，自测评分器和门禁。"
         "契约把 audit 列为必停点时，全部拦下才允许上机。"),
        (badge("人", "warn") + badge("Operator 代跑", "info"),
         "登记密封载荷。",
         "契约里每个载荷跑一次 <code>seal --payload full_v1 --file 载荷.json</code>。人给载荷，Operator 代跑命令。"),
        (badge("Executor", "ok"),
         "采基线。",
         "<code>next</code> 给 execute 任务。Executor 按口径采数，写运行记录，Operator <code>submit</code>。"
         "归档后 champion v0，工作点已选。"),
        (badge("Strategist", "acc") + badge("人", "warn"),
         "SE 审批基线，人确认立项。",
         "Operator 在立项停点前派 Strategist 看基线：口径、波动、工作点、和 SLA 的差距。"
         "要补测试场景，SE 只能提启动参数、环境变量、测试条件的变更，由人定要不要加；"
         "口径改了就 <code>version</code> +1 重新批契约、重采。"),
        (badge("Strategist", "acc") + badge("FO", "dim") + badge("Reviewer", "warn") + badge("Executor", "ok")
         + badge("引擎", "dim"),
         "内环。",
         "重复 <code>next</code> → 派子代理 → <code>submit</code>。每轮 SE 整体分析和各方向 FO 分析并行；"
         "FO 提案（带实验卡），Reviewer 评审方案逻辑，SE 排顺序；FO 实现并启动服务，Executor 发请求测量，"
         "FO 写总结和经验，SE 评估。租卡、评分、归档由引擎做；Reviewer 每 30 分钟跟踪进展，管机时的续借和叫停；"
         "到停止条件自动停。"),
        (badge("Strategist", "acc") + badge("Reviewer", "warn") + badge("Executor", "ok") + badge("引擎", "dim"),
         "收口。",
         "Strategist 写组合卡，Reviewer 审，Executor 跑终验，引擎判定。继续 <code>next</code> / <code>submit</code>，"
         "直到终验通过，或停在 <code>final_failed</code> 等人决定。"),
        (badge("Distiller", "dim") + badge("人", "warn"),
         "外环。",
         "distill 任务收提案；人逐条批 <code>proposal approve</code>，Operator 代跑 <code>release</code>。"
         "迁移评测在下一个项目做。"),
        (badge("Operator", "info"),
         "随时看。",
         "<code>status</code> 看阶段和 champion，<code>web</code> 生成页面，<code>verify</code> 查事件链和工具层指纹。"),
    ]
    body.append('<div class="panel"><ol>%s</ol>'
                '<p class="small muted">命令都在 <code>&lt;skill目录&gt;/engine/cli.py</code>。'
                '路径按正斜杠写，项目目录用绝对路径更稳。</p></div>'
                % "".join('<li>%s <b>%s</b>%s</li>' % (tags, head, rest) for tags, head, rest in steps))

    body.append('<details><summary>一份能直接用的 contract.yaml 骨架（按项目改数）</summary><div>'
                '<pre><code>contract_id: qwen_demo_20261204\n'
                'version: 1\n'
                'approved_by: human\n'
                'goal:\n'
                '  primary: ttft_ms\n'
                '  targets: {ttft_ms: 300}\n'
                '  sla: {ttft_ms: 450, tpot_ms: 11.5}\n'
                'metrics:\n'
                '  ttft_ms: {direction: lower}\n'
                '  tpot_ms: {direction: lower}\n'
                '  qps_per_card: {direction: higher}\n'
                'workload:\n'
                '  input_len: 11500\n'
                '  hit_rate_window: [0.37, 0.43]\n'
                '  concurrency_points: [1, 4, 8, 16]\n'
                '  cards: 4\n'
                '  warmup_requests: 64\n'
                '  repeats_formal: 3\n'
                'baseline: {launch: {max-num-seqs: 256}, env: {VLLM_USE_V1: "1"}}   # 可选：基线的启动参数和环境变量，改了要重采基线\n'
                'boundary: {params: true, code: true, operators: true, quant: false, speculative: true}\n'
                'accuracy:\n'
                '  small_set: {name: gsm8k_50, max_drop_items: 1}\n'
                '  mid_set: mid_v1\n'
                '  full_set: full_v1\n'
                'gates: {error_rate_max: 0.0, repeats_min: 3}\n'
                'sealed_payloads: [mid_v1, full_v1]\n'
                'adapter: raw_per_request\n'
                'budget: {npu_minutes: 720, wall_clock_hours: 24}\n'
                'stop: {no_gain_trials: 3, empty_rounds: 2}\n'
                'autonomy: {level: supervised, mandatory_stops: [contract, skill_release, budget_increase, contract_change]}\n'
                'slots:\n'
                '  - {slot_id: slot0, cards: [0, 1, 2, 3], container: perf, ports: [8000, 8003], workdir: /work/s0}\n'
                'authorized: []</code></pre>'
                '<p class="small muted">这份骨架能过 <code>validate</code>，但数要换成项目自己的。'
                '改口径要 version +1，重新 <code>approve-contract</code>，引擎会要求重采基线。</p></div></details>')

    body.append('<div class="callout why"><div class="k">三条常见处理</div>'
                '<b>回执被退：</b>按 <code>violations</code> 改输出文件，再交一次。同一任务 5 次后 '
                '<code>exhausted</code>，人看过错误跑 <code>next --redo k003</code> 重发。<br>'
                '<b>要叫停：</b>人跑 <code>stop --approver 名字 --reason 原因</code>。<br>'
                '<b>终验没过：</b>人跑 <code>resume</code> 回内环，或 <code>deliver</code> 如实交付。</div>')

    body.append('<h2>谁在做哪些事</h2>')
    body.append('<div class="role-grid">')
    roles = [
        ("Operator", "主会话担任。跑命令、派任务、把停点转达人。", ["跑 next / submit / status / transmit / dialog", "把 TaskSpec 原样交给子代理", "到点派 Reviewer 跟踪；对话房间里有人等，就派 FO 对话分身或 Executor", "人不启动 python；人批的命令由 Operator 代跑", "不做技术判断，不改状态"]),
        ("SE（Strategist）", "从顶到底看全局，管方向。", ["审基线；每轮写 SE 整体分析", "给通过的实验排顺序", "评估 FO 的总结，逐条判经验收不收", "组合卡与消融计划", "可以加载全部 skill，可以查所有找得到的代码"]),
        ("FO（每个方向一个）", "做领域分析，提实验，做实验。", ["提案带实验卡：一个方向，每轮最多 2 个", "实现、启动服务；按需申请机时", "对照预期写总结和经验", "可以加载本方向的 skill，可以查相关代码"]),
        ("Reviewer", "管方案逻辑和进展，不对参数。", ["评审方案：通过、微调、拒绝", "每 30 分钟跟踪进展；机时续借或叫停", "和 FO 经对话服务器交流，微调建议给到正在跑的 FO"]),
        ("Executor", "只操作测试机，报事实。", ["环境摸底、基线、终验", "给 FO 启动的服务发请求，采 prof", "接受「往某端口发请求」的任务", "不改口径，不判收益"]),
        ("Distiller", "项目结束把经验变成提案。", ["挑跨项目成立的结论", "一条提案一处有界改动", "不直接改 skill"]),
        ("Auditor", "当攻击方审评测器，定时查跑偏。", ["攻击清单逐条注入", "运行前后工具哈希", "不做技术结论"]),
        ("Meta-analyst", "读度量，改改进器。", ["找度量短板", "提 L0–L2 的改动", "不碰 L3"]),
    ]
    for name, desc, items in roles:
        body.append('<div class="role"><div class="n">%s</div><div class="d">%s</div><ul>%s</ul></div>'
                    % (esc(name), esc(desc), "".join("<li>%s</li>" % esc(x) for x in items)))
    body.append('</div>')
    body.append('<p class="small muted">评分器、门禁、注册表、密封库、调度器不是 agent，是代码。'
                '它们不参加会议，也不接受商量。</p>')

    body.append('<h2>三个环，改进的东西不同</h2>')
    body.append('<div class="grid3">'
                '<div class="zone write"><div class="n">内环（项目内）</div>'
                '<p class="small">每一轮改进被调优的服务：TTFT、TPOT、单卡 QPS、精度。</p></div>'
                '<div class="zone protect"><div class="n">外环（跨项目）</div>'
                '<p class="small">把项目经验蒸馏成 skill 提案，回放、迁移评测、人批后发布。</p></div>'
                '<div class="zone seal"><div class="n">元环（改进改进器）</div>'
                '<p class="small">读度量，改角色、生成器清单、排序权重、预算切分。不碰 L3。</p></div></div>')

    body.append('<h2>三个阶段走到完成</h2>')
    rows = []
    for i, (key, name, desc) in enumerate(PHASES):
        rows.append([str(i), esc(name), esc(desc),
                     '<a href="stages/%d.html">看这个阶段</a>' % i])
    body.append(table(["#", "阶段", "做什么", ""], rows))

    body.append('<h2>三个信任区</h2>')
    body.append('<div class="grid3">'
                '<div class="zone write"><div class="n">可写区 · agent</div>'
                '<p class="small">候选提案、代码分支、试次脚本、实验卡草稿、待审经验、skill 提案。'
                '每次状态跳转校验 schema。</p></div>'
                '<div class="zone protect"><div class="n">受保护区 · 只有编排器</div>'
                '<p class="small">注册表、预算账本、卡槽租约、champion 指针、已晋升经验、skill 发布。'
                '记录带哈希，只经合法跳转。</p></div>'
                '<div class="zone seal"><div class="n">密封区 · 只有密封库</div>'
                '<p class="small">全量精度集、中集、真实 shape、留出负载。agent 只拿到分数，'
                '不拿到题面和答案；每次查询计数。</p></div></div>')

    body.append('<h2>为什么这样设计</h2>')
    body.append('<div class="two"><section class="panel"><h2 class="plain">结论由数据算出</h2>'
                '<p>评分器只读原始样本，自己算中位数和波动范围。agent 写的「有效」「通过」不参与状态判断。'
                '机器判定只能被 SE 收窄，不能被放宽。</p></section>'
                '<section class="panel"><h2 class="plain">预期先写死</h2>'
                '<p>实验卡在上机前冻结哈希。预期区间、上界、推导依据都在看到数据之前定死，'
                '结果落在区间外必须归因。</p></section></div>')
    body.append('<div class="two"><section class="panel"><h2 class="plain">经验先验证再入库</h2>'
                '<p>每条经验有作用域、证据、引用结果。提案要回放，发布要人批，负结果能撤销。'
                '没有实测反馈，就不算改进。</p></section>'
                '<section class="panel"><h2 class="plain">L3 不交给自改进</h2>'
                '<p>评分器、门禁、注册表、密封库、调度器是评分标准。改进器能改评分标准，就有改动机。'
                '指向 L3 的提案只变成工程建议，交人处理。</p></section></div>')

    body.append('<h2>命令：谁跑哪条</h2>')
    rows = [
        ["<code>next</code> / <code>submit</code> / <code>status</code> / <code>render</code> / <code>web</code> / <code>verify</code> / <code>metrics</code> / <code>transmit</code>",
         "Operator（主会话）", "推进循环、交回执、看状态、生成页面、记交互链"],
        ["<code>dialog</code>", "Operator（主会话，后台跑）",
         "起本地对话服务器；子代理经 MCP（hongteng-dialog）往试次房间写提问、答复、微调建议、Executor 请求"],
        ["<code>approve-contract</code> / <code>seal</code>",
         "Operator 代跑（要用户明确答复）", "批契约、登记密封载荷；批准后冻结契约与工具层指纹"],
        ["<code>add-budget</code> / <code>stop</code> / <code>resume</code> / <code>deliver</code>",
         "Operator 代跑（要用户明确答复）", "追加机时、叫停内环、收口后回内环重做、终验未过时如实交付"],
        ["<code>audit</code>", "Operator 代跑（要用户明确答复）", "评测器自测；契约把 audit 列为必停点时才是上机前提"],
        ["<code>waive-harness</code>", "Operator 代跑（要用户明确答复）", "租约之后改过评分规则，批准复用这次测量数据"],
        ["<code>proposal approve|revoke|release|transfer-check|list</code>",
         "Operator 代跑（要用户明确答复；list 只读）", "批、撤、发布、迁移评测"],
        ["<code>experience invalidate</code>", "Operator 代跑（要用户明确答复）", "作废经验条目"],
        ["<code>vault-eval</code>", "Executor（上机者）", "密封评测，只返回分数"],
    ]
    body.append(table(["命令", "谁跑", "做什么"], rows))
    body.append('<p class="small muted">用户不启动 python。需要人拍板的命令由 Operator 在拿到明确答复后跑，'
                '<code>--approver</code> 写用户名字；没答复就不能跑。任务重试用 '
                '<code>next --redo &lt;task_id&gt;</code>，同样要用户先同意。'
                'agent 能写的只有 TaskSpec 指定的输出文件；注册表、评分器、密封载荷不在它的写入范围。</p>')

    body.append('<h2>内环什么时候停</h2>')
    rows = [[esc(STOP_CN.get(k, (k, ""))[0]), esc(d)] for k, d in [
        ("budget_exhausted", "机时账本余额为零。"),
        ("wall_clock", "契约里的可用窗口结束。"),
        ("no_gain", "连续若干试次没有改进 champion。"),
        ("no_candidates", "连续两轮准入为零，候选池也空。"),
        ("human_stop", "卡被征用、范围要变，人立即叫停。"),
        ("project_complete", "收口、终验、蒸馏都完成。"),
    ]]
    body.append(table(["停止原因", "含义"], rows))
    body.append('<div class="foot">这是从注册表实时读出的项目快照对应的系统说明；'
                '换项目后同一套规则不变。<a href="index.html">回总览</a></div>')
    return _page(ctx, "系统怎么运转", "about", "".join(body), s)


# ---------------- 入口 ----------------

def render_web(ctx, out="web") -> Path:
    """生成离线 web，返回 index.html 的路径。只读，不改变项目状态。"""
    ctx.require_contract()
    root = Path(ctx.root) / out
    (root / "stages").mkdir(parents=True, exist_ok=True)
    (root / "trials").mkdir(parents=True, exist_ok=True)
    s = flow.summary(ctx)

    (root / "index.html").write_text(_index(ctx), encoding="utf-8")
    (root / "about.html").write_text(_about(ctx), encoding="utf-8")
    (root / "chain.html").write_text(_chain_page(ctx), encoding="utf-8")
    (root / "trials" / "index.html").write_text(_trial_index(ctx), encoding="utf-8")
    for i in range(len(PHASES)):
        (root / "stages" / ("%d.html" % i)).write_text(_stage_page(ctx, i), encoding="utf-8")
    for t in ctx.reg.all("SELECT * FROM trials ORDER BY rowid"):
        (root / "trials" / ("%s.html" % t["trial_id"])).write_text(_trial_page(ctx, t), encoding="utf-8")
    return root / "index.html"
