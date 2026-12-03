#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""建实验目录骨架。

用法：
    python -I new_exp.py <项目目录> --base [--round 2]
    python -I new_exp.py <项目目录> --n 3 --topic cudagraph --fo vllm [--round 2] [--baseline exp2_20261202_gdn_fused] [--from exp2_20261202_gdn_fused] [--date 20261202] [--remote-root /home/user/workspace]

做的事：
    1. 在 <项目目录>/exps/ 下建 exp-base 或 expN_YYYYMMDD_主题。目录已存在就停下。
    2. 从 templates/ 复制实验卡模板为 EXP.md、实验报告模板为 RESULT.md，填好头部的实验名、FO、日期。
    3. 建 cmd/ log/ aiperf/ result/ parse/ prof/ hostprof/ 子目录，以及 cmd/COMMANDS.md、cmd/env_snapshot.txt 的骨架。
    4. 给了 --from 时，打印测试机上要执行的复制与 diff 命令。这些命令由测试执行，不由本脚本执行。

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
    g.add_argument("--n", type=int, help="实验编号")
    ap.add_argument("--topic", help="主题，只能用字母、数字、下划线、连字符")
    ap.add_argument("--fo", default="", help="负责的 FO 名，例如 vllm。基线不用填")
    ap.add_argument("--round", type=int, default=1, help="轮次，默认 1；第 2 轮起传 2、3…")
    ap.add_argument("--baseline", default="exp-base", help="对照实验目录名，默认 exp-base（叠加实验可填前序采纳实验名）")
    ap.add_argument("--from", dest="prev", help="上一个同拓扑实验的目录名，用于复制脚本")
    ap.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"), help="日期，默认今天")
    ap.add_argument("--remote-root", default="<测试机上的实验根目录>", help="测试机上 exps 对应的路径")
    a = ap.parse_args()

    project = Path(a.project)
    if not project.is_dir():
        fail("项目目录不存在：" + str(project))
    if not (TEMPLATES / "实验卡.md").exists() or not (TEMPLATES / "实验报告.md").exists():
        fail("找不到模板目录：" + str(TEMPLATES))
    if a.round < 1:
        fail("--round 要给一个正整数")

    if a.base:
        name = "exp-base" if a.round == 1 else "exp-base-r%d" % a.round
        fo = a.fo or "测试"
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
    author = "测试" if a.base else fo + " FO"
    ov = {"实验": name, "FO": fo, "作者": author, "日期": date, "轮次": str(a.round),
          "对照": "基线不适用" if a.base else a.baseline}
    if a.base:
        res_ov = dict(ov, 阶段="基线", 偏差归因="基线不适用")
        (exp / "RESULT.md").write_text(fill_template((TEMPLATES / "实验报告.md").read_text(encoding="utf-8"), res_ov), encoding="utf-8")
    else:
        (exp / "EXP.md").write_text(fill_template((TEMPLATES / "实验卡.md").read_text(encoding="utf-8"), ov), encoding="utf-8")
        (exp / "RESULT.md").write_text(fill_template((TEMPLATES / "实验报告.md").read_text(encoding="utf-8"), ov), encoding="utf-8")
    (exp / "cmd" / "COMMANDS.md").write_text(COMMANDS_MD, encoding="utf-8")
    (exp / "cmd" / "env_snapshot.txt").write_text(ENV_SNAPSHOT, encoding="utf-8")
    for s in SUBDIRS:
        keep = exp / s / ".gitkeep"
        if not any((exp / s).iterdir()):
            keep.write_text("", encoding="utf-8")

    print("已建实验目录：" + str(exp))
    if not a.base:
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
    else:
        print("  1. 读 EXPERIENCE.md，再填 EXP.md 的预期与理论分析四项。")
        print("  2. 把 EXP.md 交 SE 审核。通过后才上机。")
        print("  3. 开发在本地分支做，提交号和补丁放进 cmd/。")
        print("  4. 测试执行后填 RESULT.md，预期对实际、偏差归因必填。")
        print("  5. 复现清单八项全勾，实验才算完成。")


if __name__ == "__main__":
    main()
