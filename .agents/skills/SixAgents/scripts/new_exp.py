#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""建实验目录骨架。

    用法：
    python -I new_exp.py <项目目录> --base [--round 2] [--version 2]
    python -I new_exp.py <项目目录> --final [--round 2]
    python -I new_exp.py <项目目录> --n 3 --topic cudagraph --fo vllm [--round 2] [--baseline exp2_20261202_gdn_fused] [--from exp2_20261202_gdn_fused] [--date 20261202] [--remote-root /home/user/workspace]

做的事：
    1. 在 <项目目录>/exps/ 下建基线目录（首次 exp-base，同一轮重测 exp-base-v2，新一轮 exp-base-r2，
    第 2 轮起该轮内再重测 exp-base-rN-vM）、最终实验目录 exp-final，或 expN_YYYYMMDD_主题。目录已存在就停下。
    2. 从 templates/ 复制实验卡模板为 EXP.md、实验报告模板为 RESULT.md，填好头部的实验名、FO、日期。最终实验用“最终实验卡”模板：卡由 SE 写，报告由测试写。
    3. 建 cmd/ log/ aiperf/ result/ parse/ prof/ hostprof/ 子目录，以及 cmd/COMMANDS.md、cmd/env_snapshot.txt 的骨架。
    4. 给了 --from 时，打印测试机上要执行的复制与 diff 命令。这些命令由执行本实验的人（FO 或测试）在远端执行，不由本脚本执行。

在 Git Bash 里运行时，以 / 开头的参数会被自动转成 Windows 路径。传 --remote-root 时在命令前加 MSYS_NO_PATHCONV=1。
只依赖标准库。
"""
import argparse
import datetime
import re
import sys
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
SUBDIRS = ["cmd", "log", "aiperf", "result", "parse", "prof", "hostprof"]

COMMANDS_MD = """# COMMANDS

实际执行的命令，按顺序记录。别人只凭这个文件要能重跑。

代码版本：仓库、分支、提交：

## 启动（变量状态：）

```bash

```

## 压测

```bash

```

## 解析与汇总

```bash

```

## 清场

```bash

```
"""

ENV_SNAPSHOT = """# 环境快照。上机前由测试填写。每一项都要有值，没有就写“无”。
主机=
容器名与镜像=
Python / torch / torch_npu 版本=
CANN 版本=
推理框架与插件版本、提交号=
框架代码路径=
补丁与算子包状态=
卡位=
端口=
权重路径与校验值=
模型名=
"""


def fail(msg):
    print("错误：" + msg, file=sys.stderr)
    sys.exit(2)


def current_baseline(project):
    """当前基线目录名，规则和 web.py 一致：版本最大、报告判定为“有效”的基线目录。
    exp-base-r2 和 exp-base-v2 算同一版本号，并列时取轮次新的。
    没有有效基线时退回项目卡“本轮对照”所指的目录，再没有返回空串。基线重测后，新建实验的默认对照自动跟着换。"""
    root = project / "exps"
    best, best_key = None, None
    if root.is_dir():
        for d in root.iterdir():
            if not d.is_dir():
                continue
            m = re.match(r"exp-base(?:[-_](?:r(\d+))?)?(?:[-_]v(\d+))?$", d.name)
            if not m or not (re.fullmatch(r"exp-base", d.name) or m.group(1) or m.group(2)):
                continue
            rp = d / "RESULT.md"
            if not rp.exists():
                continue
            with rp.open(encoding="utf-8", errors="replace") as f:
                head = f.readline()
            if not re.search(r"判定[:：]\s*有效", head):
                continue
            v = int(m.group(2) or m.group(1) or 1)
            key = (v, int(m.group(1) or 1), d.name)
            if best_key is None or key > best_key:
                best, best_key = d.name, key
    if best:
        return best
    p = project / "PROJECT.md"
    if p.exists():
        m = re.search(r"本轮对照[)）]?[:：]\s*`?([A-Za-z0-9_\-]+)`?", p.read_text(encoding="utf-8", errors="replace"))
        if m and (root / m.group(1)).is_dir():
            return m.group(1)
    return ""


def fill_template(text, overrides):
    """把模板头部注释里的指定字段换成实际值，其余字段原样保留。"""
    out = []
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith("<!--") and "类型:" in s:
            fields = []
            for part in s[4:-3].split("|"):
                if ":" not in part:
                    continue
                k, v = (x.strip() for x in part.split(":", 1))
                v = overrides.get(k, v)
                fields.append("%s: %s" % (k, v))
            line = "<!-- " + " | ".join(fields) + " -->\n"
        out.append(line)
    return "".join(out)


def main():
    ap = argparse.ArgumentParser(description="建实验目录骨架")
    ap.add_argument("project", help="项目目录，下面有或将有 PROJECT.md 和 exps/")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--base", action="store_true", help="建基线目录 exp-base")
    g.add_argument("--final", dest="final", action="store_true", help="建最终实验目录 exp-final（第 2 轮起 exp-final-r2）")
    g.add_argument("--n", type=int, help="实验编号")
    ap.add_argument("--topic", help="主题，只能用字母、数字、下划线、连字符")
    ap.add_argument("--fo", default="", help="负责的 FO 名，例如 vllm。基线和最终实验不用填")
    ap.add_argument("--round", type=int, default=1, help="轮次，默认 1；第 2 轮起传 2、3…")
    ap.add_argument("--version", type=int, help="基线重测的版本号，和 --base 一起用：第 1 轮建 exp-base-v2，第 N 轮建 exp-base-rN-v2")
    ap.add_argument("--baseline", default="", help="对照实验目录名。不填时取当前基线（版本最大、报告判定有效的基线目录；叠加实验可填前序采纳实验名）")
    ap.add_argument("--from", dest="prev", help="上一个同拓扑实验的目录名，用于复制脚本")
    ap.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"), help="日期，默认今天")
    ap.add_argument("--remote-root", default="<测试机上的实验根目录>", help="测试机上 exps 对应的路径")
    a = ap.parse_args()

    project = Path(a.project)
    if not project.is_dir():
        fail("项目目录不存在：" + str(project))
    for tpl in ("实验卡.md", "实验报告.md", "最终实验卡.md"):
        if not (TEMPLATES / tpl).exists():
            fail("找不到模板：" + str(TEMPLATES / tpl))
    if a.round < 1:
        fail("--round 要给一个正整数")
    if a.version is not None and not a.base:
        fail("--version 只和 --base 一起用，表示同一轮内重测基线")
    if a.version is not None and a.version < 2:
        fail("--version 从 2 起，首次基线就是 exp-base")

    if a.base:
        # 第 1 轮：exp-base（同一轮内重测 exp-base-vN）。第 2 轮起：exp-base-rN，
        # 该轮内再重测 exp-base-rN-vM，轮次和版本都写进目录名，头部“轮次”也不会丢。
        if a.round == 1:
            name = "exp-base" if a.version is None else "exp-base-v%d" % a.version
        else:
            name = "exp-base-r%d" % a.round if a.version is None else "exp-base-r%d-v%d" % (a.round, a.version)
        fo = a.fo or "测试"
    elif a.final:
        name = "exp-final" if a.round == 1 else "exp-final-r%d" % a.round
        fo = a.fo or "总架构 SE"
    else:
        if a.n is None or a.n < 1:
            fail("--n 要给一个正整数")
        if not a.topic or not re.fullmatch(r"[A-Za-z0-9_\-]+", a.topic):
            fail("--topic 只能用字母、数字、下划线、连字符")
        if not re.fullmatch(r"\d{8}", a.date):
            fail("--date 的格式是 YYYYMMDD")
        if not a.fo:
            fail("要给 --fo，写负责的 FO 名")
        name, fo = "exp%d_%s_%s" % (a.n, a.date, a.topic), a.fo

    exp = project / "exps" / name
    if exp.exists():
        fail("实验目录已存在：" + str(exp))
    if not (project / "PROJECT.md").exists():
        print("提示：项目目录里还没有 PROJECT.md，先按 templates/项目卡.md 建一份。\n")

    for d in [exp] + [exp / s for s in SUBDIRS]:
        d.mkdir(parents=True, exist_ok=True)
    date = "%s-%s-%s" % (a.date[:4], a.date[4:6], a.date[6:])
    author = "测试" if a.base else ("总架构 SE" if a.final else fo + " FO")
    baseline = a.baseline or current_baseline(project) or "exp-base"  # 没指定就跟当前基线，基线重测后不用每次手填
    ov = {"实验": name, "FO": fo, "作者": author, "日期": date, "轮次": str(a.round),
          "对照": "基线不适用" if a.base else baseline}
    if a.base:
        res_ov = dict(ov, 阶段="基线", 偏差归因="基线不适用")
        (exp / "RESULT.md").write_text(fill_template((TEMPLATES / "实验报告.md").read_text(encoding="utf-8"), res_ov), encoding="utf-8")
    else:
        if a.final:
            (exp / "EXP.md").write_text(fill_template((TEMPLATES / "最终实验卡.md").read_text(encoding="utf-8"), ov), encoding="utf-8")
            res_ov = dict(ov, 阶段="汇总", 作者="测试")
        else:
            (exp / "EXP.md").write_text(fill_template((TEMPLATES / "实验卡.md").read_text(encoding="utf-8"), ov), encoding="utf-8")
            res_ov = ov
        (exp / "RESULT.md").write_text(fill_template((TEMPLATES / "实验报告.md").read_text(encoding="utf-8"), res_ov), encoding="utf-8")
    (exp / "cmd" / "COMMANDS.md").write_text(COMMANDS_MD, encoding="utf-8")
    (exp / "cmd" / "env_snapshot.txt").write_text(ENV_SNAPSHOT, encoding="utf-8")
    for s in SUBDIRS:
        keep = exp / s / ".gitkeep"
        if not any((exp / s).iterdir()):
            keep.write_text("", encoding="utf-8")

    print("已建实验目录：" + str(exp))
    if a.final:
        print("  EXP.md       最终实验卡，SE 填：最终方案、预期组合效果、消融计划、验收标准")
    elif not a.base:
        print("  EXP.md       实验卡，上机前填好理论分析四项")
    print("  RESULT.md    实验报告，出结果后填")
    print("  cmd/         脚本、COMMANDS.md、env_snapshot.txt、补丁、diff")
    print("  log/ aiperf/ result/ parse/ prof/ hostprof/")
    print()

    if a.prev:
        remote = a.remote_root.rstrip("/")
        print("在测试机上执行下面的命令，把上一个实验的脚本复制过来并保存差异。")
        print("只复制，不从零重写；差异文件用来逐行核对。\n")
        print("```bash")
        print("SRC=%s/%s/cmd" % (remote, a.prev))
        print("DST=%s/%s/cmd" % (remote, name))
        print("cp -n $SRC/*.sh $DST/ 2>/dev/null")
        print("cd $DST && for f in *.sh; do diff -u $SRC/$f $f; done > DIFF_vs_%s.txt" % a.prev)
        print("mkdir -p %s/%s/log" % (remote, name))
        print("```")
        print()

    print("接下来：")
    if a.base:
        print("  1. 按 templates/实验报告.md 填 RESULT.md，理论分析的小节写“基线不适用”。")
        print("  2. 采 device 和 host 两种 prof，解析结果放进 prof/ 和 hostprof/。")
        print("  3. 重复测量，把每个指标的波动范围写进报告。")
    elif a.final:
        print("  1. SE 按 templates/最终实验卡.md 填 EXP.md，验收门槛在看到结果前定死。")
        print("  2. 项目登记卡槽租约，派测试执行。完整组合默认单槽独占。")
        print("  3. 测试写 RESULT.md（试次对比表就是消融表）和 reports/验收报告.md，跑全量评测集。")
        print("  4. SE 在验收报告上签字。")
    else:
        print("  1. 读 EXPERIENCE.md，再填 EXP.md 的预期与理论分析四项。")
        print("  2. 把 EXP.md 交 SE 审核。通过后向项目申请卡槽与机时，获批后才能上机。")
        print("  3. 开发在本地分支做，提交号和补丁放进 cmd/。")
        print("  4. 在获批卡槽上自己执行实验（见 knowledge/remote-ops.md），跑完清场释放卡槽，再填 RESULT.md，预期对实际、偏差归因必填。")
        print("  5. 复现清单八项全勾，实验才算完成。")


if __name__ == "__main__":
    main()
