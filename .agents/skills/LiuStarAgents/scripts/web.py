#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把调优项目目录生成为一个离线 web。

用法：
    python -I web.py <项目目录> [--out web]

扫描：PROJECT.md、HANDOVER.md、EXPERIENCE.md、reports/*.md、exps/*/EXP.md 与 RESULT.md。
生成：<项目目录>/<out>/index.html、docs/N.html、exps/N.html。

只依赖标准库。生成的页面不引用任何外部资源，双击 index.html 就能看。
文档第一行的头部注释（类型、状态等）用来识别进度。头部缺失或格式不对会给出警告，页面照样生成。
"""
import argparse
import datetime
import html
import json
import posixpath
import re
import sys
from pathlib import Path
from urllib.parse import quote

DOC_ORDER = ["项目卡", "需求确认单", "模型结构报告", "分析报告", "SE点评与实验计划",
             "调优方案", "验收报告", "最终报告", "经验库", "交接文档"]
STAGES = [(0, "需求"), (1, "基线"), (2, "分析"), (3, "实验"), (4, "汇总"), (5, "报告")]
STAGE_RANK = {"未开始": 0, "进行中": 1, "暂停": 2, "完成": 3}

esc = html.escape


# ---------- 解析 ----------

def parse_header(text):
    """取第一行的头部注释，返回 key: value 字典。没有就返回空字典。"""
    for line in text.splitlines():
        s = line.strip().replace("：", ":")
        if not s:
            continue
        if s.startswith("<!--") and "类型:" in s and s.endswith("-->"):
            out = {}
            for part in s[4:-3].split("|"):
                if ":" in part:
                    k, v = part.split(":", 1)
                    out[k.strip()] = v.strip()
            return out
        return {}
    return {}


def split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def is_sep(line):
    return bool(re.fullmatch(r"\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*", line))


def parse_tables(lines):
    """返回 [(表头, 行)]。"""
    tables, i = [], 0
    while i < len(lines) - 1:
        if lines[i].strip().startswith("|") and is_sep(lines[i + 1]):
            rows, j = [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(split_row(lines[j]))
                j += 1
            tables.append((split_row(lines[i]), rows))
            i = j
        else:
            i += 1
    return tables


def section(text, title_part):
    """取二级标题含 title_part 的一节，到下一个二级标题为止。"""
    m = re.search(r"^##\s+.*" + re.escape(title_part) + r".*$", text, re.M)
    if not m:
        return ""
    rest = text[m.end():]
    n = re.search(r"^##\s+", rest, re.M)
    return rest[:n.start()] if n else rest


def tables_in(text, title_part):
    return parse_tables(section(text, title_part).splitlines())


def num(cell):
    if not cell:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", cell.replace(",", ""))
    return float(m.group()) if m else None


def parse_json(cell):
    try:
        v = json.loads(cell or "")
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def h1(text):
    m = re.search(r"^#\s+(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def strip_prefix(title, *prefixes):
    for p in prefixes:
        if title.startswith(p):
            return title[len(p):].strip()
    return title


def quicklook(text):
    """取“三十秒速览”表，返回 问题: 答案。"""
    ts = parse_tables(section(text, "三十秒速览").splitlines())
    out = {}
    if ts:
        for r in ts[0][1]:
            if len(r) >= 2:
                out[r[0]] = r[1]
    return out


def repro_count(text):
    """数复现清单里打勾的行。返回 (完成数, 总数) 或 None。"""
    ts = parse_tables(section(text, "复现清单").splitlines())
    if not ts:
        return None
    done = total = 0
    for r in ts[0][1]:
        if not r or not r[0].isdigit():
            continue
        total += 1
        if re.search(r"\[[xX]\]", r[-1]):
            done += 1
    return (done, total) if total else None


# ---------- Markdown 转网页 ----------

def inline(text, link_fn=None):
    """行内格式。先转义，再处理行内代码、链接、粗体。"""
    out, pos = [], 0
    for m in re.finditer(r"`([^`]+)`", text):
        out.append(("t", text[pos:m.start()]))
        out.append(("c", m.group(1)))
        pos = m.end()
    out.append(("t", text[pos:]))
    res = []
    for kind, s in out:
        if kind == "c":
            res.append("<code>" + esc(s) + "</code>")
            continue
        s = esc(s)

        def sub_link(m):
            href = link_fn(html.unescape(m.group(2))) if link_fn else esc(m.group(2))
            return '<a href="%s">%s</a>' % (href, m.group(1))

        s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", sub_link, s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        res.append(s)
    return "".join(res)


def render_md(text, link_fn=None):
    """把 Markdown 转成 HTML 片段。支持标题、段落、列表、表格、代码块、引用、分隔线。"""
    lines = text.splitlines()
    n = len(lines)
    out, para, quote, code = [], [], [], []
    stack = []          # 列表栈：(缩进, 标签)
    in_code = False
    quick_next = False  # 速览标题之后的第一个表格加速览样式

    def flush_para():
        if para:
            out.append("<p>" + inline(" ".join(s.strip() for s in para), link_fn) + "</p>")
            para.clear()

    def flush_quote():
        if quote:
            out.append("<blockquote>" + "<br>".join(inline(q, link_fn) for q in quote) + "</blockquote>")
            quote.clear()

    def close_list():
        while stack:
            out.append("</%s>" % stack.pop()[1])

    i = 0
    while i < n:
        line = lines[i]
        s = line.strip()
        if in_code:
            if s.startswith("```"):
                out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
                code, in_code = [], False
            else:
                code.append(line)
            i += 1
            continue
        if s.startswith("```"):
            flush_para(); close_list(); flush_quote()
            in_code = True
            i += 1
            continue
        if not s:
            flush_para(); close_list(); flush_quote()
            i += 1
            continue
        if s.startswith("<!--"):
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            flush_para(); close_list(); flush_quote()
            level, title = len(m.group(1)), m.group(2).strip()
            cls = ""
            if "三十秒速览" in title:
                cls, quick_next = ' class="quick-title"', True
            elif "自评" in title:
                cls = ' class="self-title"'
            out.append("<h%d%s>%s</h%d>" % (level, cls, inline(title, link_fn), level))
            i += 1
            continue
        if s.startswith("|") and i + 1 < n and is_sep(lines[i + 1]):
            flush_para(); close_list(); flush_quote()
            headers, rows, j = split_row(lines[i]), [], i + 2
            while j < n and lines[j].strip().startswith("|"):
                rows.append(split_row(lines[j]))
                j += 1
            cls = "quick" if quick_next else ""
            quick_next = False
            hl = {k for k, h in enumerate(headers) if "预期" in h or "实际" in h}
            if hl:
                cls = (cls + " cmp").strip()
            t = ['<div class="tbl"><table class="%s"><thead><tr>' % cls]
            t += ['<th%s>%s</th>' % (' class="hl"' if k in hl else "", inline(h, link_fn)) for k, h in enumerate(headers)]
            t.append("</tr></thead><tbody>")
            for r in rows:
                t.append("<tr>" + "".join('<td%s>%s</td>' % (' class="hl"' if k in hl else "", inline(c, link_fn))
                                          for k, c in enumerate(r)) + "</tr>")
            t.append("</tbody></table></div>")
            out.append("".join(t))
            i = j
            continue
        if s.startswith(">"):
            flush_para(); close_list()
            quote.append(s.lstrip("> ").strip())
            i += 1
            continue
        m = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if m:
            flush_para(); flush_quote()
            indent, mark, item = len(m.group(1).expandtabs(4)), m.group(2), m.group(3)
            tag = "ol" if mark[0].isdigit() else "ul"
            if stack and indent > stack[-1][0]:
                out.append("<%s>" % tag)
                stack.append((indent, tag))
            else:
                while stack and indent < stack[-1][0]:
                    out.append("</%s>" % stack.pop()[1])
                if not stack or stack[-1][1] != tag:
                    close_list()
                    out.append("<%s>" % tag)
                    stack.append((indent, tag))
            cm = re.match(r"^\[( |x|X)\]\s*(.*)$", item)
            if cm:
                done = cm.group(1).lower() == "x"
                out.append('<li class="todo%s"><span class="box"></span>%s</li>' % (" done" if done else "", inline(cm.group(2), link_fn)))
            else:
                out.append("<li>%s</li>" % inline(item, link_fn))
            i += 1
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", s):
            flush_para(); close_list(); flush_quote()
            out.append("<hr>")
            i += 1
            continue
        para.append(line)
        i += 1

    flush_para(); close_list(); flush_quote()
    if in_code and code:
        out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
    return "\n".join(out)


# ---------- 小部件 ----------

def fmt(v):
    if v is None:
        return "—"
    if abs(v - round(v)) < 1e-9:
        return "%d" % round(v)
    if abs(v) >= 100:
        return ("%.1f" % v).rstrip("0").rstrip(".")
    return ("%.2f" % v).rstrip("0").rstrip(".")


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a - b) / b * 100.0


def badge(t):
    ok = {"完成", "通过", "有效", "采纳", "一致", "达标", "达成"}
    warn = {"进行中", "待审", "草稿", "未归因", "未验证", "待定", "退回", "暂停", "实践问题", "未达成"}
    bad = {"作废", "无效", "不通过", "不采纳"}
    info = {"理论问题"}
    cls = "b-ok" if t in ok else "b-warn" if t in warn else "b-bad" if t in bad else "b-info" if t in info else "b-dim"
    return '<span class="badge %s">%s</span>' % (cls, esc(t) if t else "未填")


def bar_chart(points, target=None, w=560, h=196):
    """points: [(标签, 数值或 None, 是否基线)]。各实验相互独立，用柱状图对比，带目标虚线。"""
    vals = [v for _, v, _ in points if v is not None]
    if not vals:
        return '<div class="muted">没有数据</div>'
    extra = [target] if target is not None else []
    vmin, vmax = min(vals + extra), max(vals + extra)
    if vmax == vmin:
        span = abs(vmin) * 0.1 + 1
        lo, hi = max(0.0, vmin - span), vmax + span
    else:
        span = vmax - vmin
        lo = vmin - span * 0.35
        if vmin >= 0:
            lo = max(0.0, lo)
        hi = vmax + span * 0.25
    if hi <= lo:
        hi = lo + 1.0
    L, R, T, B = 68, 22, 22, 34
    base_y = h - B
    Y = lambda v: T + (base_y - T) * (1 - (v - lo) / (hi - lo))
    n = len(points)
    slot = (w - L - R) / max(n, 1)
    bw = min(64.0, slot * 0.48)
    o = ['<svg viewBox="0 0 %d %d" class="chart" role="img">' % (w, h),
         '<rect width="%d" height="%d" fill="var(--panel)"/>' % (w, h)]
    for k in range(3):
        v = lo + (hi - lo) * k / 2
        y = Y(v)
        o.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="var(--line)"/>' % (L, w - R, y, y))
        o.append('<text x="%d" y="%.1f" class="ax ax-y">%s</text>' % (L - 6, y + 4, fmt(v)))
    for i, (lab, v, is_base) in enumerate(points):
        cx = L + slot * (i + 0.5)
        o.append('<text x="%.1f" y="%d" class="ax">%s</text>' % (cx, h - 12, esc(lab)))
        if v is not None:
            y = Y(v)
            bh = max(4.0, base_y - y)
            by = base_y - bh
            fill = "var(--info)" if is_base else "var(--acc)"
            o.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="4" fill="%s" fill-opacity="0.88"/>' % (cx - bw / 2, by, bw, bh, fill))
            o.append('<text x="%.1f" y="%.1f" class="val">%s</text>' % (cx, by - 6, fmt(v)))
    if target is not None:
        y = Y(target)
        o.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="var(--warn)" stroke-width="1.5" stroke-dasharray="5,4"/>' % (L, w - R, y, y))
        o.append('<text x="%d" y="%.1f" class="ax tgt">目标 %s</text>' % (w - R, max(T + 10, y - 5), fmt(target)))
    o.append("</svg>")
    return "".join(o)


# ---------- 收集 ----------

def read(path):
    return path.read_text(encoding="utf-8", errors="replace")


def exp_key(d):
    m = re.match(r"exp(\d+)", d.name)
    return (0, 0, d.name) if d.name == "exp-base" else (1, int(m.group(1)) if m else 10 ** 6, d.name)


def load_docs(project, warnings):
    docs = []

    def add(src, kind):
        text = read(src)
        h = parse_header(text)
        if not h:
            warnings.append("第一行没有头部注释，按“%s”处理：%s" % (kind, src))
        docs.append({"src": src, "type": h.get("类型", kind), "title": h1(text) or src.stem,
                     "text": text, "header": h, "kind": kind})

    if (project / "PROJECT.md").exists():
        add(project / "PROJECT.md", "项目卡")
    for p in sorted((project / "reports").glob("*.md")) if (project / "reports").is_dir() else []:
        add(p, p.stem)
    if (project / "EXPERIENCE.md").exists():
        add(project / "EXPERIENCE.md", "经验库")
    if (project / "HANDOVER.md").exists():
        add(project / "HANDOVER.md", "交接文档")
    for d in docs:
        d["order"] = DOC_ORDER.index(d["type"]) if d["type"] in DOC_ORDER else len(DOC_ORDER)
    docs.sort(key=lambda d: (d["order"], d["title"]))
    for k, d in enumerate(docs, 1):
        d["page"] = "docs/%02d.html" % k
    return docs


def load_exps(project, warnings):
    exps = []
    root = project / "exps"
    if not root.is_dir():
        return exps
    for d in sorted((p for p in root.iterdir() if p.is_dir()), key=exp_key):
        ep, rp = d / "EXP.md", d / "RESULT.md"
        if not ep.exists() and not rp.exists():
            continue
        e = {"dir": d, "name": d.name, "exp": None, "res": None, "header": {}, "quick": {}}
        if ep.exists():
            e["exp"] = read(ep)
            h = parse_header(e["exp"])
            if not h:
                warnings.append("实验卡没有头部注释：" + str(ep))
            e["header"].update(h)
        if rp.exists():
            e["res"] = read(rp)
            h = parse_header(e["res"])
            if not h:
                warnings.append("实验报告没有头部注释：" + str(rp))
            for k in ("判定", "机时", "指标", "预期", "偏差归因", "状态"):
                if k in h:
                    e["header"][k] = h[k]
        title = strip_prefix(h1(e["exp"] or ""), "实验卡：") or strip_prefix(h1(e["res"] or ""), "实验报告：")
        e["title"] = title or d.name
        for text in (e["exp"], e["res"]):
            if text:
                for k, v in quicklook(text).items():
                    e["quick"].setdefault(k, v)
        e["metrics"] = parse_json(e["header"].get("指标"))
        e["expect"] = parse_json(e["header"].get("预期"))
        if "指标" in e["header"] and not e["metrics"]:
            warnings.append("头部的“指标”不是合法 JSON，已忽略：%s" % rp)
        e["minutes"] = num(e["header"].get("机时"))
        e["repro"] = repro_count(e["res"]) if e["res"] else None
        exps.append(e)
    for k, e in enumerate(exps, 1):
        e["page"] = "exps/%02d.html" % k
    return exps


def load_project_card(project, docs, exps):
    text = docs[0]["text"] if docs and docs[0]["type"] == "项目卡" else ""
    metrics = []
    for headers, rows in tables_in(text, "目标与指标"):
        idx = {h: i for i, h in enumerate(headers)}

        def cell(r, name):
            i = idx.get(name)
            return r[i] if i is not None and i < len(r) else ""

        for r in rows:
            if cell(r, "指标"):
                traw = cell(r, "目标").strip()
                araw = cell(r, "达成").strip()
                metrics.append({"name": cell(r, "指标"), "key": cell(r, "键"), "base": num(cell(r, "基线")),
                                "target": num(traw), "target_raw": traw, "cur": num(cell(r, "当前")),
                                "achieved": araw not in ("", "—", "-", "否", "待填")})
        break
    declared = {}
    for _, rows in tables_in(text, "阶段状态"):
        for r in rows:
            m = re.match(r"(\d)", r[0]) if r else None
            if m and len(r) > 1 and r[1]:
                declared[int(m.group(1))] = r[1]
    budget = used = None
    for _, rows in tables_in(text, "机时"):
        for r in rows:
            if r and num(r[0]) is not None:
                budget = num(r[0])
                used = num(r[1]) if len(r) > 1 else None
    return text, metrics, declared, budget, used


def derive_stages(project, docs, exps):
    def state(name_part):
        for d in docs:
            if name_part in d["src"].name:
                return "完成" if d["header"].get("状态") == "完成" else "进行中"
        return "未开始"

    def has_exp(base):
        return any(e["name"] == "exp-base" for e in exps) if base else any(e["name"] != "exp-base" for e in exps)

    analysis_types = {"模型结构报告", "分析报告", "SE点评与实验计划"}
    derived = {
        0: state("需求确认单"),
        1: ("完成" if any(e["name"] == "exp-base" and e["header"].get("状态") == "完成" for e in exps)
            else "进行中" if has_exp(True) else "未开始"),
        2: state("SE点评与实验计划") if state("SE点评与实验计划") != "未开始"
             else "进行中" if any(d["type"] in analysis_types for d in docs) else "未开始",
        3: ("完成" if state("调优方案") == "完成" else "进行中" if has_exp(False) else "未开始"),
        4: ("完成" if state("验收报告") == "完成" and state("调优方案") == "完成"
            else "进行中" if state("调优方案") != "未开始" or state("验收报告") != "未开始" else "未开始"),
        5: state("最终报告"),
    }
    return derived


def stage_statuses(declared, derived):
    """项目卡填了“暂停”就以它为准；其余情况取两者中更靠后的状态。"""
    out = {}
    for k, _ in STAGES:
        d, v = declared.get(k), derived.get(k, "未开始")
        if d == "暂停":
            out[k] = d
        else:
            out[k] = d if STAGE_RANK.get(d, 0) >= STAGE_RANK.get(v, 0) else v
    return out


# ---------- 页面 ----------

CSS = """
:root{--bg:#0f1419;--panel:#151d26;--line:#26313f;--line2:#1b2430;--txt:#d8dee9;--dim:#8b98a5;--acc:#e9a23b;
--good:#69e0b9;--bad:#ff8e91;--warn:#ffc36a;--info:#7cc7ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.75 -apple-system,"PingFang SC","Microsoft YaHei",system-ui,sans-serif}
.layout{display:grid;grid-template-columns:260px 1fr;min-height:100vh}
nav{background:var(--panel);border-right:1px solid var(--line);padding:18px 14px;position:sticky;top:0;max-height:100vh;overflow:auto}
nav .brand{font-weight:700;font-size:15px;margin:0 0 2px}
nav .sub{color:var(--dim);font-size:12px;margin-bottom:12px}
nav h2{font-size:12px;color:var(--dim);margin:14px 0 4px;letter-spacing:.06em;border:0;padding:0}
nav a{display:block;color:var(--txt);text-decoration:none;padding:4px 8px;border-radius:6px;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
nav a:hover{background:var(--line2)}
nav a.here{background:var(--line);color:var(--acc)}
main{padding:26px 36px;max-width:1200px;min-width:0}
a{color:var(--info)}
h1{font-size:24px;margin:0 0 6px}
h2{font-size:18px;margin:28px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}
h2.quick-title{color:var(--acc);border-color:var(--acc)}
h2.self-title{color:var(--good);border-color:var(--good)}
h3{font-size:15px;margin:18px 0 6px;color:var(--dim)}
p{margin:8px 0}
code{background:var(--panel);padding:1px 5px;border-radius:4px;font-size:13px}
pre{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto}
pre code{background:none;padding:0}
blockquote{border-left:3px solid var(--acc);margin:10px 0;padding:4px 14px;color:var(--dim);background:var(--panel)}
hr{border:0;border-top:1px solid var(--line);margin:22px 0}
table{border-collapse:collapse;width:100%;margin:10px 0 20px;font-size:14px;font-variant-numeric:tabular-nums}
.tbl{overflow-x:auto;margin:10px 0 20px}
.tbl table{margin:0}
th,td{border:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top;min-width:72px}
th{background:var(--panel);color:var(--dim);font-weight:600;white-space:nowrap}
tr:nth-child(even) td{background:rgba(255,255,255,.015)}
table.quick{border:2px solid var(--acc)}
table.quick th{width:220px;color:var(--acc);background:rgba(233,162,59,.08);white-space:normal}
table.quick td{font-weight:600}
th.hl,td.hl{background:rgba(233,162,59,.09)}
li.todo{list-style:none;margin-left:-18px}
li.todo .box{display:inline-block;width:13px;height:13px;border:1px solid var(--dim);border-radius:3px;margin-right:8px;vertical-align:-1px}
li.todo.done .box{background:var(--good);border-color:var(--good)}
.meta{color:var(--dim);font-size:13px;margin:2px 0 14px}
.meta .badge{margin-right:6px}
.muted{color:var(--dim)}
.foot{color:var(--dim);font-size:12px;margin-top:44px;border-top:1px solid var(--line);padding-top:8px}
.badge{display:inline-block;padding:0 8px;border-radius:10px;font-size:12px;border:1px solid var(--line);line-height:20px;white-space:nowrap}
.b-ok{color:var(--good);border-color:var(--good)}
.b-warn{color:var(--warn);border-color:var(--warn)}
.b-bad{color:var(--bad);border-color:var(--bad)}
.b-info{color:var(--info);border-color:var(--info)}
.b-dim{color:var(--dim)}
.pipe{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;margin:16px 0 6px}
.stage{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.stage .n{color:var(--dim);font-size:12px}
.stage .t{font-weight:600;margin-top:2px}
.stage .s{font-size:12px;margin-top:8px}
.stage.done{border-color:var(--good)}
.stage.doing{border-color:var(--acc)}
.stage.pause{border-color:var(--bad)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:16px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card .k{color:var(--dim);font-size:12px}
.card .v{font-size:24px;font-weight:600;margin-top:2px}
.card .v small{font-size:13px;color:var(--dim);font-weight:400}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px}
.legend{display:flex;gap:16px;align-items:center;font-size:12px;color:var(--dim);margin:0 0 10px}
.legend .sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.legend .sw-line{display:inline-block;width:16px;height:0;border-top:2px dashed var(--warn);margin-right:5px;vertical-align:3px}
.chart-box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px}
.chart-box .t{font-size:13px;font-weight:600;margin-bottom:4px}
.chart{width:100%;height:auto;display:block}
.chart .ax{fill:var(--dim);font-size:11px;text-anchor:middle}
.chart .ax-y{text-anchor:end}
.chart .val{fill:var(--txt);font-size:11px;text-anchor:middle;font-weight:600}
.chart .tgt{fill:var(--warn);text-anchor:end}
.exp-list{display:flex;flex-direction:column;gap:16px;margin:12px 0 24px}
.exp-card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 18px}
.exp-card:hover{border-color:var(--acc)}
.exp-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding-bottom:8px;margin-bottom:10px}
.exp-title{font-size:16px;font-weight:700;color:var(--txt);text-decoration:none}
.exp-title:hover{color:var(--acc)}
.exp-id{color:var(--info);font-family:ui-monospace,Consolas,monospace;font-size:14px}
.exp-enter{font-size:13px;color:var(--info);text-decoration:none;white-space:nowrap}
.exp-enter:hover{text-decoration:underline}
.exp-meta{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;font-size:13px;color:var(--dim);margin-bottom:10px}
.exp-kv{display:grid;grid-template-columns:96px 1fr;gap:4px 12px;font-size:14px;margin:0 0 10px}
.exp-kv dt{color:var(--dim)}
.exp-kv dd{margin:0}
.exp-card .tbl{margin:8px 0 2px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:28px}
.two>section{min-width:0}
@media (max-width:1000px){.layout{grid-template-columns:1fr}nav{position:static;max-height:none}
.two{grid-template-columns:1fr}.pipe{grid-template-columns:repeat(3,1fr)}.exp-kv{grid-template-columns:1fr}main{padding:18px}}
"""


def page(title, nav, body, css=CSS):
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><style>%s</style></head><body>'
            '<div class="layout"><nav>%s</nav><main>%s</main></div></body></html>' % (esc(title), css, nav, body))


def rel(target, active):
    """从 active 页面指向 target 的相对路径。"""
    if active == "index.html":
        return target
    d = posixpath.dirname(active)
    return posixpath.relpath(target, d) if d else target


def make_link_fn(project, base, active, pages):
    def fn(href):
        if href.startswith(("#", "http://", "https://", "mailto:")):
            return esc(href)
        path, _, frag = href.partition("#")
        target = next((c for c in (project / path, base / path) if c.is_file()), None)
        if target is None:
            return esc(href)
        try:
            inside = target.resolve().relative_to(project.resolve()).as_posix()
        except ValueError:
            return esc(href)
        page_ = pages.get(target.resolve())
        prefix = "../" if active == "index.html" else "../../"
        new = rel(page_, active) if page_ else prefix + inside
        return esc(quote(new, safe="/:#._-~") + (("#" + frag) if frag else ""))
    return fn


def main():
    ap = argparse.ArgumentParser(description="把调优项目目录生成为离线 web")
    ap.add_argument("project", help="项目目录")
    ap.add_argument("--out", default="web", help="输出目录，默认 web")
    a = ap.parse_args()

    project = Path(a.project).resolve()
    if not project.is_dir():
        sys.exit("错误：项目目录不存在：" + str(project))
    out = project / a.out
    (out / "docs").mkdir(parents=True, exist_ok=True)
    (out / "exps").mkdir(parents=True, exist_ok=True)
    for old in list(out.glob("*.html")) + list((out / "docs").glob("*.html")) + list((out / "exps").glob("*.html")):
        old.unlink()

    warnings = []
    docs = load_docs(project, warnings)
    exps = load_exps(project, warnings)
    proj_text, metrics, declared, budget, used_declared = load_project_card(project, docs, exps)
    statuses = stage_statuses(declared, derive_stages(project, docs, exps))
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    proj_title = strip_prefix(h1(proj_text), "") if proj_text else project.name
    pages = {d["src"].resolve(): d["page"] for d in docs}
    for e in exps:  # 链接到实验卡或实验报告时，跳到实验页
        pages[(e["dir"] / "EXP.md").resolve()] = e["page"]
        pages[(e["dir"] / "RESULT.md").resolve()] = e["page"]
    goal = ""
    m = re.search(r"^一句话目标[:：]\s*(.*)$", proj_text, re.M)
    if m:
        goal = m.group(1).strip()

    base = next((e for e in exps if e["name"] == "exp-base"), None)
    base_metrics = base["metrics"] if base else {}
    used = sum(e["minutes"] for e in exps if e["minutes"] is not None)
    repro_open = [e for e in exps if e["repro"] and e["repro"][0] < e["repro"][1]]

    def nav(active):
        o = ['<div class="brand">%s</div><div class="sub">生成于 %s</div>' % (esc(proj_title), now),
             '<a class="%s" href="%s">进度首页</a>' % ("here" if active == "index.html" else "", rel("index.html", active)),
             "<h2>文档</h2>"]
        o += ['<a class="%s" href="%s" title="%s">%s</a>' % ("here" if d["page"] == active else "", rel(d["page"], active),
                                                           esc(d["title"]), esc(d["title"])) for d in docs]
        o.append("<h2>实验</h2>")
        for e in exps:
            label = "基线" if e["name"] == "exp-base" else e["name"]
            o.append('<a class="%s" href="%s" title="%s">%s</a>' % ("here" if e["page"] == active else "", rel(e["page"], active),
                                                                esc(e["title"]), esc(label)))
        if not exps:
            o.append('<span class="muted" style="font-size:12px;padding:0 8px">还没有实验</span>')
        return "".join(o)

    # ---- 文档页 ----
    for d in docs:
        body = []
        if d["type"] == "经验库":
            entries = re.findall(r"^##\s+(E-.*?)\s*$", d["text"], re.M)
            valid = len(re.findall(r"^- 状态[:：]\s*有效", d["text"], re.M))
            body.append('<table class="quick"><tbody><tr><th>条目数</th><td>%d</td></tr>'
                        '<tr><th>其中有效</th><td>%d</td></tr>'
                        '<tr><th>为什么要有它</th><td>记下理论预测错了的地方。做理论分析之前先读。</td></tr></tbody></table>'
                        % (len(entries), valid))
        body.append(render_md(d["text"], make_link_fn(project, d["src"].parent, d["page"], pages)))
        st = d["header"].get("状态", "")
        body.append('<div class="foot">来源：%s · 状态：%s · 由 web.py 生成，不要手改本页</div>'
                    % (esc(d["src"].resolve().relative_to(project).as_posix()), esc(st) or "未填"))
        (out / d["page"]).write_text(page(d["title"], nav(d["page"]), "".join(body)), encoding="utf-8")

    # ---- 实验页 ----
    key_name = {x["key"]: x["name"] for x in metrics if x["key"]}
    for e in exps:
        h = e["header"]
        is_base = e["name"] == "exp-base"
        est = num(h.get("预计机时"))
        est_s = "（预计 %s）" % fmt(est) if est is not None else ""
        if is_base and not e["exp"]:
            head = ("<h1>%s</h1><div class='meta'>作者：%s · 状态 %s · 报告判定 %s · "
                    "机时 %s 分钟</div>") % (
                esc(e["title"]), esc(h.get("作者", "测试")), badge(h.get("状态")),
                badge(h.get("判定")), fmt(e["minutes"]))
            cmp_html = ""
            right = render_md(e["res"], make_link_fn(project, e["dir"], e["page"], pages)) if e["res"] else "<p class='muted'>没有实验报告。</p>"
            body = head + right
        else:
            head = ("<h1>%s</h1><div class='meta'>FO：%s · 状态 %s · SE 审核 %s · 报告判定 %s · 偏差归因 %s · "
                    "机时 %s 分钟%s</div>") % (
                esc(e["title"]), esc(h.get("FO", "—")), badge(h.get("状态")), badge(h.get("审核")),
                badge(h.get("判定")), badge(h.get("偏差归因")), fmt(e["minutes"]), est_s)
            rows = []
            for k, v in e["metrics"].items():
                b, ex = base_metrics.get(k), e["expect"].get(k)
                rows.append("<tr><td>%s</td><td>%s</td><td class='hl'>%s</td><td class='hl'>%s</td><td>%s</td><td>%s</td></tr>" % (
                    esc(key_name.get(k, k)), fmt(b), fmt(ex), fmt(v), sf(pct(v, b)), sf(pct(v, ex))))
            cmp_html = ('<h2 class="quick-title">预期对实际</h2><div class="tbl"><table class="cmp"><thead><tr><th>指标</th><th>基线</th>'
                        '<th class="hl">预期</th><th class="hl">实际</th><th>相对基线</th><th>相对预期</th></tr></thead>'
                        '<tbody>' + "".join(rows) + "</tbody></table></div>") if rows else \
                '<h2 class="quick-title">预期对实际</h2><p class="muted">实验报告头部的“指标”和“预期”还没填。</p>'
            left = render_md(e["exp"], make_link_fn(project, e["dir"], e["page"], pages)) if e["exp"] else "<p class='muted'>没有实验卡。</p>"
            right = render_md(e["res"], make_link_fn(project, e["dir"], e["page"], pages)) if e["res"] else "<p class='muted'>没有实验报告。</p>"
            body = head + cmp_html + '<div class="two"><section><h2>实验卡</h2>' + left + '</section><section><h2>实验报告</h2>' + right + "</section></div>"
        (out / e["page"]).write_text(page(e["title"], nav(e["page"]), body), encoding="utf-8")

    # ---- 首页 ----
    b = ["<h1>%s</h1><div class='meta'>%s</div>" % (esc(proj_title), esc(goal) or "项目卡里还没写一句话目标")]
    b.append('<div class="pipe">')
    for k, name in STAGES:
        s = statuses.get(k, "未开始")
        cls = {"完成": "done", "进行中": "doing", "暂停": "pause"}.get(s, "")
        b.append('<div class="stage %s"><div class="n">阶段 %d</div><div class="t">%s</div><div class="s">%s</div></div>'
                 % (cls, k, name, badge(s)))
    b.append("</div>")
    targeted = [x for x in metrics if x["target_raw"]]
    achieved = sum(1 for x in targeted if x["achieved"])
    b.append('<div class="cards">')
    b.append('<div class="card"><div class="k">目标达成</div><div class="v">%d <small>/ %d 项</small></div></div>' % (achieved, len(targeted)))
    b.append('<div class="card"><div class="k">机时已用</div><div class="v">%s <small>/ 预算 %s 分钟</small></div></div>' % (fmt(used), fmt(budget)))
    b.append('<div class="card"><div class="k">实验数</div><div class="v">%d <small>含基线</small></div></div>' % len(exps))
    b.append('<div class="card"><div class="k">经验条目</div><div class="v">%d</div></div>'
             % (len(re.findall(r"^##\s+E-", next((d["text"] for d in docs if d["type"] == "经验库"), ""), re.M))))
    b.append('<div class="card"><div class="k">复现清单未勾完</div><div class="v">%d <small>个实验</small></div></div>' % len(repro_open))
    b.append("</div>")

    b.append("<h2>目标与指标</h2>")
    if metrics:
        b.append("<table><thead><tr><th>指标</th><th>键</th><th>基线</th><th>目标</th><th>当前</th><th>达成</th></tr></thead><tbody>")
        for x in metrics:
            ach = badge("达成" if x["achieved"] else "未达成") if x["target_raw"] else '<span class="muted">—</span>'
            b.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                esc(x["name"]), esc(x["key"]), fmt(x["base"]), esc(x["target_raw"]) or "—", fmt(x["cur"]), ach))
        b.append("</tbody></table>")
    else:
        b.append("<p class='muted'>项目卡的“目标与指标”表还没填。</p>")

    b.append("<h2>各实验指标对比</h2>")
    if metrics:
        b.append("<div class='legend'><span><i class='sw' style='background:var(--info)'></i>基线</span>"
                 "<span><i class='sw' style='background:var(--acc)'></i>独立实验</span>"
                 "<span><i class='sw-line'></i>目标值</span></div><div class='charts'>")
        for x in metrics:
            pts = [(("基线" if e["name"] == "exp-base" else re.sub(r"_\d{8}.*$", "", e["name"])),
                    e["metrics"].get(x["key"]), e["name"] == "exp-base")
                   for e in exps if x["key"]]
            b.append("<div class='chart-box'><div class='t'>%s</div>%s</div>" % (esc(x["name"]), bar_chart(pts, x["target"])))
        b.append("</div>")
    else:
        b.append("<p class='muted'>项目卡的目标表填了“键”之后，这里会出现柱状图对比。</p>")

    b.append("<h2>实验（%d 个）</h2>" % len(exps))
    if exps:
        b.append("<div class='exp-list'>")
        kv_order = ["想验证什么", "做了什么", "预期效果", "结果", "和预期比", "结论", "能否复现"]
        for e in exps:
            h = e["header"]
            is_base = e["name"] == "exp-base"
            href = rel(e["page"], "index.html")
            title_txt = e["title"] if e["title"] != e["name"] else ""
            title_html = "<span class='exp-id'>%s</span>%s" % (esc(e["name"]), (" · " + esc(title_txt)) if title_txt else "")
            meta = ["<span>FO：%s</span>" % esc(h.get("FO") or ("测试" if is_base else "—"))]
            if not is_base:
                meta.append("<span>卡审核 %s</span>" % badge(h.get("审核")))
            meta.append("<span>报告判定 %s</span>" % badge(h.get("判定")))
            if not is_base:
                meta.append("<span>偏差归因 %s</span>" % badge(h.get("偏差归因")))
            meta.append("<span>机时 %s 分钟</span>" % fmt(e["minutes"]))
            if e["repro"]:
                done, total = e["repro"]
                rcls = "b-ok" if done == total else "b-warn"
                meta.append("<span>复现 <span class='badge %s'>%d/%d</span></span>" % (rcls, done, total))

            kv_items = []
            for k in kv_order:
                v = e["quick"].get(k, "").strip()
                if v and not (is_base and k == "和预期比"):
                    kv_items.append("<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)))
            kv_html = "<dl class='exp-kv'>%s</dl>" % "".join(kv_items) if kv_items else ""

            m_html = ""
            if e["metrics"]:
                if is_base:
                    mrows = ["<tr><td>%s</td><td>%s</td></tr>" % (esc(key_name.get(k, k)), fmt(v))
                             for k, v in e["metrics"].items()]
                    m_html = ("<div class='tbl'><table><thead><tr><th>指标</th><th>基线实测</th></tr></thead>"
                              "<tbody>" + "".join(mrows) + "</tbody></table></div>")
                else:
                    mrows = []
                    for k, v in e["metrics"].items():
                        bv, ex = base_metrics.get(k), e["expect"].get(k)
                        mrows.append("<tr><td>%s</td><td>%s</td><td class='hl'>%s</td><td class='hl'>%s</td><td>%s</td><td>%s</td></tr>" % (
                            esc(key_name.get(k, k)), fmt(bv), fmt(ex), fmt(v), sf(pct(v, bv)), sf(pct(v, ex))))
                    m_html = ("<div class='tbl'><table class='cmp'><thead><tr><th>指标</th><th>基线</th>"
                              "<th class='hl'>预期</th><th class='hl'>实际</th><th>相对基线</th><th>相对预期</th></tr></thead>"
                              "<tbody>" + "".join(mrows) + "</tbody></table></div>")

            b.append("<article class='exp-card'>"
                     "<div class='exp-head'><a class='exp-title' href='%s'>%s</a>"
                     "<a class='exp-enter' href='%s'>进入实验页 →</a></div>"
                     "<div class='exp-meta'>%s</div>%s%s</article>"
                     % (href, title_html, href, "".join(meta), kv_html, m_html))
        b.append("</div>")
    else:
        b.append("<p class='muted'>还没有实验。用 scripts/new_exp.py --base 建基线目录。</p>")

    b.append("<h2>文档</h2>")
    if docs:
        b.append("<table><thead><tr><th>文档</th><th>类型</th><th>状态</th><th>作者</th><th>日期</th></tr></thead><tbody>")
        for d in docs:
            h = d["header"]
            b.append("<tr><td><a href='%s'>%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                d["page"], esc(d["title"]), esc(d["type"]), badge(h.get("状态")), esc(h.get("作者", "—")), esc(h.get("日期", "—"))))
        b.append("</tbody></table>")
    nxt = section(proj_text, "下一步")
    if nxt.strip():
        b.append("<h2>下一步</h2>" + render_md(nxt))
    (out / "index.html").write_text(page(proj_title + " · 进度", nav("index.html"), "".join(b)), encoding="utf-8")

    print("已生成：" + str(out / "index.html"))
    print("  文档 %d 份，实验 %d 个（含基线）" % (len(docs), len(exps)))
    for w in warnings:
        print("  警告：" + w)


def sf(p):
    """带正负号的百分比。"""
    return "—" if p is None else "%+.1f%%" % p


if __name__ == "__main__":
    main()
