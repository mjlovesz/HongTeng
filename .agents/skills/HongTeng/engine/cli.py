#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""红藤 RSI 引擎的命令入口。

    python -I cli.py <命令> --project <项目目录> [...]

命令（每条都幂等，可以重跑）：
  next                 拿下一步：一个 TaskSpec（派给子代理）或一个停点。能派的活并行派：连着跑 next，
                       每次给一个还没派过的任务，直到返回里带 reissued: true（在途任务里最早的一个），这一轮就派完了。
                       同一个 task_id 不要重复派发；status 的 in_flight 列出全部在途任务。
                       返回的 status 里有三样主会话要用：track_due_in（离下一次进展跟踪还有几分钟，按它定计时器）、
                       dialog.need_stand_in（有提问没人答的房间，要派 FO 对话分身）、
                       dialog.exec_pending（有 FO 请 Executor 往端口发请求的房间，要派 Executor）
  submit --task k003   收回执：校验子代理写的输出文件，通过才跳转状态
  status               看阶段、轮次、预算、champion、试次、任务、对话房间
  render               从注册表生成 STATE.md
  web                  从注册表生成离线 web（总览、交互链、阶段页、试次页、系统说明）
  transmit             记一条交互链：用户答复、派发消息、子代理进度、叫停。引擎自己的
                       任务、回执、租约、评分、密封查询会自动上链，不用重复记。--file 可批量补记。
                       子代理之间的对话由对话服务器记在 dialog/ 下，不走这条
  dialog [--port N]    【主会话在后台跑】起本地对话服务器。子代理经 MCP（hongteng-dialog）往房间里写消息。
                       同一个项目的服务器还在跑就直接用它。--stop 停掉它
  verify               校验事件日志的链、末条记录和工具层指纹；ok 为 true 才算完整
  人跑的命令（agent 不跑）：
  approve-contract --approver 名字      批契约，冻结契约和工具层指纹
  waive-harness --trial t001 --approver 名字 --reason 原因
                                       租约之后工具层变过，人批准这次测量数据仍可用于新评分
  add-budget --minutes N --approver 名字
  stop --approver 名字 --reason 原因      resume --approver 名字      deliver --approver 名字
  audit [--allow-legacy]               评测器审计：内置攻击清单逐条注入，按内置标准契约跑，全部拦下才记通过。
                                       它是改过 engine 之后的自测；契约的 mandatory_stops 里列了 audit，才在上机前必停
  seal --payload 名字 --file 载荷.json    登记密封载荷
  proposal approve|revoke|release --id p001 --approver 名字；proposal transfer-check
  experience invalidate --id x001 --reason 原因；experience migrate（旧 state.db 迁成 Markdown）
  Executor 跑的命令（只返回分数）：
  vault-eval --payload 名字 --endpoint 服务地址 --trial 试次编号
只依赖标准库。输出一律是 UTF-8 的 JSON。

退出码：0 正常；2 命令出错或回执被拒（stdout 里仍有 ok=false 和原因）；verify 整体不过时 ok=false 但退出码是 0，调用方要看 ok。
停点（kind=stop）不是错误，reason 是停的原因：audit_required、seal_required、waiting、final_failed、awaiting_human_approval、
project_complete 等，action 里写了接下来由谁做什么。契约把 audit 列为必停点而审计没过时，除摸底（survey）外不发任何任务。

文件落点：
  <项目>/contract.yaml、state.db（含链式事件日志和 transmits 交互链）、tasks/、trials/、final/、STATE.md
  <skill>/experience/entries/     跨项目经验库，一条一个 Markdown，进 git
  <skill>/experience/proposals/   外环提案，一条一个 Markdown
  <skill>/experience/releases.md、skill_use.md   发布记录和使用记录，Markdown 表
  <项目>/experience/entries/      项目经验，x 开头，进项目 git
  <项目>/experience/cites.jsonl   引用明细
  ~/.hongteng/chain.key          事件日志的 HMAC 密钥，丢了就无法再校验旧的链
  ~/.hongteng/heads/*.head       每个项目事件日志的末条记录，放在项目外，用来发现「删掉日志末尾」

流程：approve-contract → next 给摸底 → audit → seal → next 给基线执行 → 内环（每轮：SE 整体分析 analyze 和提案 propose
同时发 → 审方案 review_card → SE 排顺序 order → 实现 implement → 部署 deploy → 测量 execute → 总结 summarize → 裁定 verdict；
在途试次每 30 分钟跟踪 track）→ stop 或自动收口 → plan_final/review_final/execute_final → distill →
proposal approve/release → project_complete。终验没过停在 final_failed：人跑 resume 回内环重做，或 deliver 如实交付。

样例回放（核对评分和手写报告对不对得上）：
  python -I -X utf8 replay_sample.py [--sample 样例目录] [--out 目录]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # -I 下不会自动加路径
from engine import audit as audit_mod  # noqa: E402
from engine import chain as chain_mod  # noqa: E402
from engine import common  # noqa: E402
from engine import dialog as dialog_mod  # noqa: E402
from engine import experience as exp_mod  # noqa: E402
from engine import flow  # noqa: E402
from engine import metrics as metrics_mod  # noqa: E402
from engine import project as project_mod  # noqa: E402
from engine import proposals  # noqa: E402
from engine import render as render_mod  # noqa: E402
from engine import util  # noqa: E402
from engine import vault as vault_mod  # noqa: E402
from engine import webview  # noqa: E402
from engine.registry import jload  # noqa: E402

HUMAN_ONLY = {"approve-contract", "waive-harness", "add-budget", "stop", "resume", "deliver", "audit", "seal",
              "proposal", "experience"}


def build_parser():
    ap = argparse.ArgumentParser(prog="cli.py", description="红藤 RSI 引擎")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--project", required=True, help="项目目录")
        s.add_argument("--skill-dir", default=None, help="skill 目录，默认按本文件位置推算")
        s.add_argument("--tasks-root", default=None, help="密封载荷的根目录，默认是仓库下的 tasks/")
        return s

    p("next", "拿下一步 TaskSpec 或停点；连着跑到返回带 reissued 为止").add_argument("--redo", metavar="TASK", help="把用尽重试的任务重新发出")
    p("submit", "交回执").add_argument("--task", required=True)
    st = p("status", "看状态")
    st.add_argument("--events", type=int, default=0, help="同时列出最近 N 条事件")
    p("render", "生成 STATE.md")
    w = p("web", "生成离线 web")
    w.add_argument("--out", default="web", help="输出目录，相对项目目录，默认 web")
    p("verify", "校验事件日志和工具层指纹").add_argument("--audit", action="store_true", help="同时重跑评测器审计（只报告，不记）")
    p("metrics", "算内环度量")

    t = p("transmit", "【主会话跑】记一条交互链")
    t.add_argument("--file", default=None, help="批量 JSON 列表：每项字段同下面，英文键 key/at/time_note/from/to/...")
    t.add_argument("--key", default=None, help="幂等键，同一条重跑不重复记")
    t.add_argument("--at", default=None, help="发生时间，带时区，例如 2026-12-05T02:25:00+08:00；默认现在")
    t.add_argument("--time-note", dest="time_note", default=None, help="时间怎么来的：精确 / 推定 / 未记录")
    t.add_argument("--from", dest="from_who", default=None)
    t.add_argument("--to", dest="to_who", default=None)
    t.add_argument("--channel", default="消息", help="载体：命令、任务书、派发消息、产出文件、用户对话、远端直连、对话房间")
    t.add_argument("--purpose", default=None)
    t.add_argument("--payload", default=None, help="传了什么")
    t.add_argument("--result", default=None)
    t.add_argument("--artifact", default=None, help="落在哪，写路径")
    t.add_argument("--stage", default=None, help="环节，页面按它分组")
    t.add_argument("--task", dest="task_id", default=None, help="关联的任务号")
    t.add_argument("--actor", default="operator")

    d = p("dialog", "【主会话在后台跑】起本地对话服务器，子代理经 MCP 往房间里写消息")
    d.add_argument("--port", type=int, default=0, help="监听端口，默认自动挑一个空闲的")
    d.add_argument("--stop", action="store_true", help="停掉在跑的对话服务器，不起新的")

    a = p("approve-contract", "【人跑】批契约")
    a.add_argument("--approver", required=True)
    a = p("waive-harness", "【人跑】豁免一条租约的工具层检查")
    a.add_argument("--trial", required=True)
    a.add_argument("--approver", required=True)
    a.add_argument("--reason", required=True)
    a = p("add-budget", "【人跑】追加机时")
    a.add_argument("--minutes", type=int, required=True)
    a.add_argument("--approver", required=True)
    a.add_argument("--reason", default="")
    a = p("stop", "【人跑】叫停内环")
    a.add_argument("--approver", required=True)
    a.add_argument("--reason", default="未写原因")
    p("resume", "【人跑】收口后回内环").add_argument("--approver", required=True)
    p("deliver", "【人跑】终验没过，如实交付").add_argument("--approver", required=True)

    a = p("audit", "【人跑】评测器审计")
    a.add_argument("--allow-legacy", action="store_true", help="允许回放用的 legacy_metrics 适配器")
    a.add_argument("--approver", default="human")

    a = p("seal", "【人跑】登记密封载荷")
    a.add_argument("--payload", required=True)
    a.add_argument("--file", required=True)

    a = sub.add_parser("vault-eval", help="【Executor 跑】密封评测，只返回分数")
    a.add_argument("--project", required=True)
    a.add_argument("--skill-dir", default=None)
    a.add_argument("--tasks-root", default=None)
    a.add_argument("--payload", required=True)
    a.add_argument("--endpoint", required=True, help="OpenAI 兼容的 completions 地址")
    a.add_argument("--trial", required=True, help="试次编号")

    a = p("proposal", "【人跑】提案的批准、撤销、发布")
    a.add_argument("action", choices=["approve", "revoke", "release", "transfer-check", "list"])
    a.add_argument("--id", default=None)
    a.add_argument("--approver", default="human")
    a.add_argument("--note", default="未写原因")

    a = p("experience", "【人跑】经验库")
    a.add_argument("action", choices=["invalidate", "list", "migrate"])
    a.add_argument("--id", default=None)
    a.add_argument("--reason", default="未写原因")
    return ap


def _emit(obj, code=0):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    return code


def main(argv=None) -> int:
    try:
        a = build_parser().parse_args(argv)
    except SystemExit as ex:  # argparse 的帮助和报错
        return int(ex.code or 0)

    if a.cmd == "vault-eval":
        try:
            ctx = project_mod.Project(a.project, a.skill_dir, a.tasks_root)
            ctx.require_contract()
            try:
                v = vault_mod.Vault(ctx.tasks_root)
                try:
                    return _emit(v.evaluate(ctx, a.trial, a.payload, a.endpoint))
                finally:
                    v.close()
            finally:
                ctx.close()
        except Exception as ex:
            return _emit({"ok": False, "error": str(ex)}, 2)

    if a.cmd in HUMAN_ONLY:
        print("提示：这条命令由人执行，agent 不跑。", file=sys.stderr)

    if a.cmd == "dialog":
        # 对话服务器不开项目的注册表：注册表只有引擎一个写入口。它只往项目目录的 dialog/ 下追加记录
        if a.stop:
            return _emit(dialog_mod.stop())
        out = dialog_mod.start(a.project, a.port)
        srv = out.pop("_server", None)
        if srv is None:
            return _emit(out)
        _emit(dict(out, listening=True))
        try:
            srv.serve()
        except KeyboardInterrupt:
            pass
        finally:
            srv.close()
        return _emit({"ok": True, "stopped": True, "url": out["url"]})

    try:
        ctx = project_mod.Project(a.project, a.skill_dir, a.tasks_root)
    except Exception as ex:
        return _emit({"ok": False, "error": str(ex)}, 2)
    try:
        if a.cmd == "seal":
            v = vault_mod.Vault(ctx.tasks_root)
            try:
                return _emit(v.seal(a.payload, a.file, "human"))
            finally:
                v.close()
        if a.cmd == "resume":
            ctx.require_contract()  # summary() 要读 goal/metrics，先把契约载入
            return _emit({"ok": True, "status": flow.resume(ctx, a.approver)})
        if a.cmd == "deliver":
            ctx.require_contract()
            return _emit({"ok": True, "status": flow.deliver(ctx, a.approver)})
        if a.cmd == "transmit":
            if a.file:
                return _emit({"ok": True, **chain_mod.record_many(ctx, chain_mod.load_batch(a.file), a.actor)})
            item = {"key": a.key, "at": a.at, "time_note": a.time_note, "from": a.from_who,
                    "to": a.to_who, "channel": a.channel, "purpose": a.purpose, "payload": a.payload,
                    "result": a.result, "artifact": a.artifact, "stage": a.stage, "task_id": a.task_id}
            added = chain_mod.record(ctx, item, a.actor)
            return _emit({"ok": True, "added": 1 if added else 0, "skipped": [] if added else [a.key]})
        if a.cmd == "approve-contract":
            # 不走 require_contract：改版后文件哈希和冻结值不同，前置检查会先把这次合法批准挡住。
            # approve_contract 自己读文件、校验并比对版本号。
            return _emit({"ok": True, "status": flow.approve_contract(ctx, a.approver)})
        if a.cmd == "waive-harness":
            return _emit({"ok": True, **flow.waive_harness(ctx, a.trial, a.approver, a.reason)})
        ctx.require_contract()
        if a.cmd == "next":
            if a.redo:
                flow.redo(ctx, a.redo)
            return _emit(flow.next_task(ctx))
        if a.cmd == "submit":
            out = flow.submit(ctx, a.task)
            return _emit(out, 0 if out["ok"] else 2)  # 被拒时退出码非零，驱动脚本不用解析输出也知道
        if a.cmd == "status":
            out = flow.summary(ctx)
            out["tasks"] = [dict(r) for r in ctx.reg.all("SELECT task_id, kind, ref, status, attempts FROM tasks ORDER BY rowid")]
            if a.events:
                out["events"] = []
                for r in ctx.reg.all("SELECT seq, at, actor, kind, ref, detail FROM events ORDER BY seq DESC LIMIT ?", a.events):
                    e = dict(r)
                    e["detail"] = jload(e["detail"])
                    out["events"].append(e)
            return _emit(out)
        if a.cmd == "render":
            return _emit({"ok": True, "path": str(render_mod.render(ctx))})
        if a.cmd == "web":
            return _emit({"ok": True, "path": str(webview.render_web(ctx, a.out))})
        if a.cmd == "verify":
            live = ctx.reg.all("SELECT trial_id, card_sha256 FROM trials WHERE card_sha256 IS NOT NULL AND card_sha256!=''"
                               " AND status IN ('planned','prepared','deferred','leased','running')")
            changed = [t["trial_id"] for t in live
                       if not (ctx.trial_dir(t["trial_id"]) / "card.yaml").is_file()
                       or util.sha256_file(ctx.trial_dir(t["trial_id"]) / "card.yaml") != t["card_sha256"]]
            out = {"chain_broken": ctx.reg.verify_chain(), "chain_keyed": util.chain_keyed(),
                   "tail_removed": not ctx.reg.head_ok(),
                   "harness_ok": ctx.reg.meta_get("harness_sha256") in (None, ctx.harness),
                   "cards_changed": changed, "audit_ok": common.audit_ok(ctx)}
            out["ok"] = not (out["chain_broken"] or out["tail_removed"] or changed) and out["harness_ok"] and out["audit_ok"]
            return _emit(out)
        if a.cmd == "metrics":
            return _emit(metrics_mod.compute(ctx))
        if a.cmd == "add-budget":
            return _emit({"ok": True, "budget": flow.add_budget(ctx, a.minutes, a.approver, a.reason)})
        if a.cmd == "stop":
            return _emit({"ok": True, "status": flow.request_stop(ctx, a.approver, a.reason)})
        if a.cmd == "audit":
            return _emit(audit_mod.run(ctx, a.approver, a.allow_legacy))
        if a.cmd == "proposal":
            if a.action == "approve":
                return _emit(proposals.approve(ctx, a.id, a.approver))
            if a.action == "revoke":
                return _emit(proposals.revoke(ctx, a.id, a.approver, a.note))
            if a.action == "release":
                return _emit(proposals.release(ctx, a.id, a.approver))
            if a.action == "transfer-check":
                return _emit(proposals.transfer_check(ctx))
            return _emit(proposals.pending(ctx))
        if a.cmd == "experience":
            if a.action == "invalidate":
                exp_mod.invalidate(ctx, a.id, a.reason)
                return _emit({"ok": True, "id": a.id})
            if a.action == "migrate":
                return _emit(dict(exp_mod.migrate_legacy(ctx), ok=True))
            rows = exp_mod.load_entries(ctx)
            return _emit([{"experience_id": r.get("experience_id"), "kind": r.get("kind"),
                           "statement": r.get("statement"), "status": r.get("status"),
                           "stats": r.get("stats") or {}, "source": r.get("source"),
                           "path": r.get("path")} for r in rows])
    except Exception as ex:
        viol = getattr(ex, "violations", None)
        return _emit({"ok": False, "error": str(ex), "violations": viol}, 2)
    finally:
        ctx.close()
    return _emit({"ok": False, "error": "没有这个命令"}, 2)


if __name__ == "__main__":
    sys.exit(main())
