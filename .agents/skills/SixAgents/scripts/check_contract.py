#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只校验契约，不批准。

    python -I scripts/check_contract.py <项目目录>
    python -I scripts/check_contract.py --file <契约文件>

用引擎自己的校验（engine.contract.validate）检查契约草稿，把全部问题一次列出来。
不写注册表，不记事件，不改任何文件。批准要由人跑 engine/cli.py approve-contract。
--file 用来检查不在项目目录里的契约，比如模板本身。

退出码：0 没有问题；2 有问题或读不了。输出是 UTF-8 的 JSON。只依赖标准库。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # -I 下不会自动加路径
from engine import contract as contract_mod  # noqa: E402
from engine import yamllite  # noqa: E402


def check(path) -> dict:
    """返回 ok、problems（拦住批准的问题）、tips（不拦，但值得看一眼）、摘要。"""
    try:
        obj = yamllite.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as ex:
        return {"ok": False, "file": str(path), "problems": ["读不了契约：" + str(ex)], "tips": [], "summary": None}
    if not isinstance(obj, dict):
        return {"ok": False, "file": str(path), "problems": ["契约顶层要是映射"], "tips": [], "summary": None}
    problems, tips = contract_mod.validate(obj), []
    acc = obj.get("accuracy")
    if isinstance(acc, dict) and not problems:
        if acc.get("mid_set") and "mid_set_max_drop_items" not in acc:
            tips.append("accuracy.mid_set_max_drop_items 没写：中集比基线少答对的题数上限，默认等于小集的 max_drop_items")
        if acc.get("full_set") and "full_set_max_drop_items" not in acc:
            tips.append("accuracy.full_set_max_drop_items 没写：全量集比基线少答对的题数上限，默认是 0，一题都不能少")
    slots = obj.get("slots")
    if isinstance(slots, list):
        bound = [s for s in slots if isinstance(s, dict) and s.get("cpus")]
        if len(slots) > 1 and not bound:
            tips.append("没有卡槽写 cpus：默认每个卡槽绑一组自己的 CPU 核，减少并行试次互相影响")
        elif 0 < len(bound) < len(slots):
            tips.append("有的卡槽写了 cpus，有的没写：默认每个卡槽都绑 CPU，没绑的槽会和别人抢 CPU")
        cap = (obj.get("strategy") or {}).get("max_active_trials")
        if len(slots) == 1:
            tips.append("契约只配了 1 个卡槽：同一时间只有一个试次在机器上，后面的试次排队等它")
        elif not cap:
            tips.append("契约配了 %d 个卡槽，没写 strategy.max_active_trials：在途试次上限默认是 %d（卡槽数的两倍）"
                        % (len(slots), max(2, 2 * len(slots))))
        elif cap < len(slots):
            tips.append("strategy.max_active_trials 是 %d，比卡槽数 %d 还少：卡槽用不满" % (cap, len(slots)))
    if isinstance(obj.get("authorized"), list) and not obj["authorized"]:
        tips.append("authorized 是空的：用户原话里授权过的事（可用时段、能不能清场、用哪几张卡）要记进来，后面不再问")
    return {"ok": not problems, "file": str(path), "problems": problems, "tips": tips,
            "summary": {k: obj.get(k) for k in ("contract_id", "version", "goal", "workload", "boundary", "accuracy",
                                                "budget", "stop", "authorized", "slots", "strategy")}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="check_contract.py", description="只校验契约，不批准")
    ap.add_argument("project", nargs="?", help="项目目录，里面有 contract.yaml")
    ap.add_argument("--file", help="直接指定契约文件")
    a = ap.parse_args(argv)
    path = Path(a.file) if a.file else (Path(a.project) / "contract.yaml" if a.project else None)
    if path is None:
        ap.error("要给项目目录，或者用 --file 指定契约文件")
    out = check(path)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
