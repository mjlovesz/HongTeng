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
# 每个阶段放哪些文档类型。实验目录不在这里，按阶段单独取。
STAGE_DOCS = {
    0: ["需求确认单"],
    1: [],
    2: ["模型结构报告", "分析报告", "SE点评与实验计划"],
    3: [],
    4: ["调优方案", "验收报告"],
    5: ["最终报告", "交接文档"],
}
STAGE_DESC = {
    0: "目标与指标、测试口径、未决问题、环境核对。",
    1: "基线实测数据、逐轮数据、波动范围，以及 device 和 host 两种 prof。",
    2: "模型结构与 prof 耗时分析、各方向分析报告、SE 点评与实验计划。",
    3: "各独立实验的指标对比、实验卡与实验报告、经验条目。",
    4: "调优方案与验收报告。",
    5: "最终报告与交接文档。",
}
STAGE_EXPECT = {
    0: "reports/需求确认单.md",
    1: "exps/exp-base/RESULT.md",
    2: "reports/模型结构报告.md、各 FO 的 reports/分析报告_<FO>.md、reports/SE点评与实验计划.md",
    3: "exps/expN_YYYYMMDD_主题/ 下的 EXP.md 与 RESULT.md",
    4: "reports/调优方案.md、reports/验收报告.md",
    5: "reports/最终报告.md、HANDOVER.md",
}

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


def labeled_line(text, label):
    """取以“label：”开头的那一行，返回冒号后面的内容。"""
    m = re.search(r"^\s*(?:[-*+]\s*)?" + re.escape(label) + r"\s*[：:]\s*(.+)$", text or "", re.M)
    return m.group(1).strip() if m else ""


SCAFFOLD_MARKERS = ("由 SE 填写", "<一句话标题>", "<一句话目标>", "<一句话，能被数据回答>",
                    "<FO 名>", "<显示名>", "<项目名>", "YYYY-MM-DD", "<方向>")


def strip_comments(text):
    """去掉单行 HTML 注释。模板的填写说明都写在注释里，判断是否未填时不算正文。"""
    return "\n".join(l for l in (text or "").splitlines() if not l.strip().startswith("<!--"))


def is_scaffold(text, title=""):
    """文档是否还是未填的模板脚手架：标题是尖括号占位，或正文留着模板提示句。注释里的说明不算。"""
    if title and ("<" in title or "一句话标题" in title):
        return True
    t = strip_comments(text)
    return any(m in t for m in SCAFFOLD_MARKERS)


def clean_title(title, fallback):
    """标题是模板占位符时，退回文件名或目录名。"""
    t = (title or "").strip()
    if not t or "<" in t or "一句话标题" in t:
        return fallback
    return t


def se_verdict(text):
    """取“SE 结论”一节：结论列和表后面的意见。返回 (结论, 意见)。这一节是三级标题，section() 只认二级，所以单独取。

    模板脚手架里的提示句（“由 SE 填写……”）不算结论，直接丢弃，避免未填的报告被显示成已有结论。
    """
    m = re.search(r"^#{2,6}[ \t]+.*SE 结论[ \t]*$", text or "", re.M)
    if not m:
        return "", ""
    rest = text[m.end():]
    n = re.search(r"^#{2,6}[ \t]+", rest, re.M)
    sec = rest[:n.start()] if n else rest
    verdicts, notes, lines, i = [], [], sec.splitlines(), 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|") and i + 1 < len(lines) and is_sep(lines[i + 1]):
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                r = split_row(lines[j])
                if r and r[0] and r[0] not in ("—", "-") and not is_scaffold(r[0]):
                    verdicts.append(r[0])
                j += 1
            i = j
            continue
        if s and not s.startswith("<!--") and not is_scaffold(s):
            notes.append(s)
        i += 1
    return "；".join(verdicts), " ".join(notes).strip()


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
    """行内格式。先转义，再处理行内代码、图片、链接、粗体、斜体、删除线、勾选框和证据标签。"""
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

        def sub_img(m):
            src = link_fn(html.unescape(m.group(2))) if link_fn else esc(m.group(2))
            return '<img src="%s" alt="%s">' % (src, m.group(1))

        def sub_link(m):
            href = link_fn(html.unescape(m.group(2))) if link_fn else esc(m.group(2))
            return '<a href="%s">%s</a>' % (href, m.group(1))

        s = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", sub_img, s)
        s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", sub_link, s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", s)
        s = re.sub(r"(?<![A-Za-z0-9_\\])\*([^*\n]+)\*(?![A-Za-z0-9_])", r"<em>\1</em>", s)
        s = re.sub(r"\[[xX]\]", '<span class="chk done" title="已完成">✓</span>', s)
        s = re.sub(r"\[ \]", '<span class="chk" title="未完成"></span>', s)
        s = re.sub(r"【(实测|源码|推算|未定论)】", lambda m: '<span class="ev ev-%s">【%s】</span>' % (
            {"实测": "ok", "源码": "info", "推算": "warn", "未定论": "dim"}[m.group(1)], m.group(1)), s)
        res.append(s)
    return "".join(res)


def render_md(text, link_fn=None):
    """把 Markdown 转成 HTML 片段。支持标题、段落、列表、表格、代码块、引用、分隔线。

    正文里的模板占位句（“由 SE 填写……”“YYYY-MM-DD”等）不渲染。表格行和注释原样保留。
    """
    lines = [l for l in text.splitlines()
             if l.strip().startswith(("|", "<!--")) or not is_scaffold(l)]
    n = len(lines)
    out, para, quote, code = [], [], [], []
    stack = []          # 列表栈：(缩进, 标签)
    in_code = False
    first_table = True  # 正文第一张表是这份报告的重点，加强调样式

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
            cls = ' class="self-title"' if "自评" in title else ""
            out.append("<h%d%s>%s</h%d>" % (level, cls, inline(title, link_fn), level))
            i += 1
            continue
        if s.startswith("|") and i + 1 < n and is_sep(lines[i + 1]):
            flush_para(); close_list(); flush_quote()
            headers, rows, j = split_row(lines[i]), [], i + 2
            while j < n and lines[j].strip().startswith("|"):
                rows.append(split_row(lines[j]))
                j += 1
            cls = "quick" if first_table else ""
            first_table = False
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
    if abs(v) >= 1:
        return ("%.2f" % v).rstrip("0").rstrip(".")
    return ("%.3f" % v).rstrip("0").rstrip(".")


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a - b) / b * 100.0


def badge(t):
    ok = {"完成", "通过", "有效", "采纳", "一致", "达标", "达成"}
    warn = {"进行中", "待审", "草稿", "未归因", "未验证", "待定", "退回", "暂停", "实践问题", "未达成", "待填"}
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


def round_of(header, name=""):
    """取文档或实验的轮次号，默认 1。优先读头部“轮次”，其次读文件名 rN_ / -rN。"""
    v = header.get("轮次") if header else None
    if v:
        m = re.search(r"\d+", str(v))
        if m:
            return max(1, int(m.group()))
    m = re.match(r"r(\d+)_", name, re.I) or re.search(r"-r(\d+)$", name, re.I)
    return max(1, int(m.group(1))) if m else 1


def exp_key(d):
    if d.name == "exp-base":
        return (0, 1, d.name)
    mb = re.match(r"exp-base-r(\d+)$", d.name)
    if mb:
        return (0, int(mb.group(1)), d.name)
    m = re.match(r"exp(\d+)", d.name)
    return (1, int(m.group(1)) if m else 10 ** 6, d.name)


def load_docs(project, warnings):
    docs = []

    def add(src, kind):
        text = read(src)
        h = parse_header(text)
        if not h:
            warnings.append("第一行没有头部注释，按“%s”处理：%s" % (kind, src))
        docs.append({"src": src, "type": h.get("类型", kind), "title": clean_title(h1(text), src.stem),
                     "text": text, "header": h, "kind": kind, "round": round_of(h, src.name)})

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
        d["voided"] = is_voided(d)
        if d["voided"]:
            suffix = void_suffix(d)
            if "作废" not in d["title"]:
                d["title"] = d["title"] + ("（%s）" % suffix if suffix else "（作废）")
            d["header"]["状态"] = "作废"
    docs.sort(key=lambda d: (d["order"], -d["round"], d["voided"], d["title"]))
    for k, d in enumerate(docs, 1):
        d["page"] = "docs/%02d.html" % k
    return docs


def is_voided(d):
    """文件名或头部状态、判定里写了“作废”的文档，按作废处理。"""
    if "作废" in d["src"].stem:
        return True
    return any("作废" in str(d["header"].get(k, "")) for k in ("状态", "判定"))


def void_suffix(d):
    """作废文档标题后的区分后缀，取文件名里类型名之后的部分，如“旧TP1prof·作废”。"""
    stem, typ = d["src"].stem, d["type"]
    if typ and stem.startswith(typ):
        stem = stem[len(typ):]
    stem = re.sub(r"^r\d+_", "", stem)
    return stem.strip("_-").replace("_", "·")


def load_exps(project, warnings):
    exps = []
    root = project / "exps"
    if not root.is_dir():
        return exps
    for d in sorted((p for p in root.iterdir() if p.is_dir()), key=exp_key):
        ep, rp = d / "EXP.md", d / "RESULT.md"
        if not ep.exists() and not rp.exists():
            continue
        e = {"dir": d, "name": d.name, "exp": None, "res": None, "header": {}, "aim": "",
             "verdict": "", "opinion": "", "scaffold": False}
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
            for k in ("判定", "机时", "指标", "预期", "偏差归因", "状态", "轮次", "对照"):
                if k in h:
                    e["header"][k] = h[k]
        title = strip_prefix(h1(e["exp"] or ""), "实验卡：") or strip_prefix(h1(e["res"] or ""), "实验报告：")
        e["title"] = clean_title(title, d.name)
        e["is_base"] = d.name == "exp-base" or bool(re.match(r"exp-base-r\d+$", d.name))
        e["round"] = round_of(e["header"], d.name)
        e["baseline"] = e["header"].get("对照") or ("基线不适用" if e["is_base"] else "exp-base")
        e["aim"] = labeled_line(e["exp"], "要回答的问题")
        e["verdict"], e["opinion"] = se_verdict(e["res"]) if e["res"] else ("", "")
        e["scaffold"] = is_scaffold(e["res"], title) if e["res"] else False
        def header_json(key):
            raw = (e["header"].get(key) or "").strip()
            if not raw:
                return {}
            try:
                v = json.loads(raw)
            except ValueError:
                warnings.append("头部的“%s”不是合法 JSON，已忽略：%s" % (key, rp))
                return {}
            if not isinstance(v, dict):
                warnings.append("头部的“%s”不是 JSON 对象，已忽略：%s" % (key, rp))
                return {}
            return v

        e["metrics"] = header_json("指标")
        e["expect"] = header_json("预期")
        e["minutes"] = num(e["header"].get("机时"))
        e["repro"] = repro_count(e["res"]) if e["res"] else None
        e["extras"] = [(p, read(p)) for p in sorted(d.glob("*.md")) if p.name not in ("EXP.md", "RESULT.md")]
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
            if d.get("voided"):
                continue
            if name_part in d["src"].name:
                return "完成" if d["header"].get("状态") == "完成" else "进行中"
        return "未开始"

    def has_exp(base):
        return any(e["is_base"] for e in exps) if base else any(not e["is_base"] for e in exps)

    analysis_types = {"模型结构报告", "分析报告", "SE点评与实验计划"}
    derived = {
        0: state("需求确认单"),
        1: ("完成" if any(e["is_base"] and e["header"].get("状态") == "完成" for e in exps)
            else "进行中" if has_exp(True) else "未开始"),
        2: state("SE点评与实验计划") if state("SE点评与实验计划") != "未开始"
             else "进行中" if any(d["type"] in analysis_types for d in docs) else "未开始",
        3: ("完成" if state("调优方案") == "完成" else "进行中" if has_exp(False) else "未开始"),
        4: ("完成" if state("验收报告") == "完成" and state("调优方案") == "完成"
            else "进行中" if state("调优方案") != "未开始" or state("验收报告") != "未开始" else "未开始"),
        5: state("最终报告"),
    }
    return derived


def load_plan(docs, exps):
    """取最新一轮 SE 点评里的“实验计划”表，与真实实验目录对齐。返回 (计划文档, 计划行)。

    列名按关键字匹配，兼容不同写法：编号可用 exp1 / E1 / 1；目标列可叫“一句话目标”“改什么”“实验”；
    机时列可叫“预计机时”“预计机时（die·min）”。
    """
    cands = [d for d in docs if d["type"] == "SE点评与实验计划" and not d.get("voided")]
    if not cands:
        return None, []
    doc = max(cands, key=lambda x: x["round"])
    rows, seen = [], set()
    for headers, trows in tables_in(doc["text"], "实验计划"):
        idx = {h.strip(): i for i, h in enumerate(headers)}

        def col(r, *keywords):
            for kw in keywords:
                for name, i in idx.items():
                    if kw in name and i < len(r):
                        v = r[i].strip()
                        if v:
                            return v
            return ""

        for r in trows:
            no = col(r, "编号", "#", "ID")
            if not no:
                continue
            mb = re.search(r"exp-?base(?:-r(\d+))?", no, re.I)
            if mb:
                key = "exp-base" + (("-r" + mb.group(1)) if mb.group(1) else "")
            else:
                mn = re.search(r"(\d+)", no)
                if not mn:
                    continue
                key = "exp%d" % int(mn.group(1))
            if key in seen:
                continue
            seen.add(key)
            e = next((x for x in exps if x["name"].lower().startswith(key)), None)
            if e and e["res"] and not e.get("scaffold"):
                verdict = e["header"].get("判定") or "未验证"
                state = "完成" if verdict == "有效" else ("进行中" if verdict == "未验证" else verdict)
            elif e:
                verdict, state = "未出结果", "进行中"
            else:
                verdict, state = "未开始", "未开始"
            est_raw = col(r, "预计机时")
            change = col(r, "改什么", "改动")
            aim = col(r, "一句话目标", "实验", "目标")
            rows.append({"no": no, "key": key,
                         "fo": col(r, "负责 FO", "FO", "负责"),
                         "aim": aim,
                         "change": "" if change == aim else change,
                         "gain": col(r, "预期收益"),
                         "est": num(est_raw), "est_raw": est_raw,
                         "prio": col(r, "优先级"),
                         "deps": col(r, "依赖", "前置", "并行"),
                         "kind": col(r, "只改参数", "改动", "实验卡"),
                         "exp": e, "state": state, "verdict": verdict,
                         "used": e["minutes"] if e else None})
    rows.sort(key=lambda p: (0 if p["key"].startswith("exp-base") else 1,
                             int(re.sub(r"\D", "", p["key"]) or 0)))
    return doc, rows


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
nav details.nav-grp{margin:2px 0}
nav summary.nav-st{list-style:none;display:flex;align-items:center;gap:4px;border-radius:6px;cursor:pointer;user-select:none}
nav summary.nav-st::-webkit-details-marker{display:none}
nav summary.nav-st::before{content:"▸";width:14px;flex-shrink:0;text-align:center;color:var(--dim);font-size:11px;transition:transform .15s}
nav details.nav-grp[open]>summary.nav-st::before{transform:rotate(90deg)}
nav summary.nav-st>a{flex:1;min-width:0;padding:4px 6px}
nav a.nav-empty{display:flex;align-items:center;gap:4px;padding:4px 6px 4px 20px;color:var(--dim)}
nav a.nav-empty:hover{color:var(--txt)}
nav .nav-sub{margin:2px 0 6px 12px;padding-left:8px;border-left:1px solid var(--line)}
nav .nav-sub a{font-size:12.5px;color:var(--dim);padding:3px 8px}
nav .nav-sub a:hover{color:var(--txt)}
nav .nav-sub a.here{color:var(--acc)}
nav .dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;margin-right:4px;background:var(--line)}
nav .dot.done{background:var(--good)}
nav .dot.doing{background:var(--acc)}
nav .dot.pause{background:var(--bad)}
main{padding:26px 36px;max-width:1200px;min-width:0}
a{color:var(--info)}
h1{font-size:24px;margin:0 0 6px}
h2{font-size:18px;margin:28px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}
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
table.quick th{color:var(--acc);background:rgba(233,162,59,.08)}
th.hl,td.hl{background:rgba(233,162,59,.09)}
li.todo{list-style:none;margin-left:-18px}
li.todo .box{display:inline-block;width:13px;height:13px;border:1px solid var(--dim);border-radius:3px;margin-right:8px;vertical-align:-1px}
li.todo.done .box{background:var(--good);border-color:var(--good)}
.plan-list{margin:10px 0 6px}
.plan-item{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--line);border-radius:8px;padding:10px 14px;margin:0 0 10px}
.plan-item.p-done{border-left-color:var(--good)}
.plan-item.p-doing{border-left-color:var(--acc)}
.plan-item.p-todo{border-left-color:var(--line)}
.plan-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:13px}
.plan-no{font-weight:700;font-size:15px;color:var(--info)}
.plan-fo{color:var(--dim)}
.plan-time{color:var(--dim);margin-left:auto}
.plan-aim{font-size:15px;font-weight:600;margin:6px 0 2px}
.plan-meta{display:grid;grid-template-columns:88px 1fr;gap:2px 10px;margin:6px 0 0;font-size:13px}
.plan-meta dt{color:var(--dim)}
.plan-meta dd{margin:0}
.chk{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;border:1px solid var(--dim);border-radius:3px;font-size:11px;line-height:1;vertical-align:-2px;margin-right:4px}
.chk.done{background:var(--good);border-color:var(--good);color:#0f1419;font-weight:700}
.ev{font-size:12px;font-weight:600}
.ev-ok{color:var(--good)}.ev-info{color:var(--info)}.ev-warn{color:var(--warn)}.ev-dim{color:var(--dim)}
main img{max-width:100%;height:auto;border-radius:8px;border:1px solid var(--line);margin:8px 0}
.md-tabs{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 18px}
.md-tab{display:inline-flex;align-items:center;gap:6px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px 12px;font-size:13px;color:var(--txt);text-decoration:none}
.md-tab:hover{border-color:var(--acc);color:var(--acc)}
.md-pane{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 20px;margin:0 0 20px;min-width:0}
.md-pane-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding-bottom:8px;margin-bottom:12px}
.md-pane-head .src{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--dim)}
.md-pane-head .title{font-size:16px;font-weight:700;color:var(--acc)}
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
.stage{display:block;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px;text-decoration:none;color:var(--txt);transition:border-color .15s,transform .15s}
.stage:hover{border-color:var(--acc);transform:translateY(-2px)}
.stage .n{color:var(--dim);font-size:12px}
.stage .t{font-weight:600;margin-top:2px}
.stage .s{font-size:12px;margin-top:8px}
.stage .c{color:var(--dim);font-size:12px;margin-top:4px}
.stage.done{border-color:var(--good)}
.stage.doing{border-color:var(--acc)}
.stage.pause{border-color:var(--bad)}
.stage.here{outline:2px solid var(--acc);outline-offset:1px}
.stagebar{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;margin:0 0 20px}
.stagebar .stage{padding:8px 10px}
.stagebar .stage .s{margin-top:4px;display:inline-block}
.stagebar .stage .c{display:none}
.stagebar .stage .n{font-size:11px}
.stagebar .stage .t{font-size:14px}
.stage-head{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:10px;padding:14px 18px;margin:0 0 20px}
.stage-head .path{color:var(--info);font-size:13px}
.stage-head .path span{color:var(--dim)}
.doc-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;margin:0 0 22px}
.doc-card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.doc-card:hover{border-color:var(--acc)}
.doc-card .ty{color:var(--dim);font-size:12px}
.doc-card .ti{font-size:15px;font-weight:600;margin-top:2px}
.doc-card .ti a{color:var(--txt);text-decoration:none}
.doc-card .ti a:hover{color:var(--acc)}
.doc-card .st{margin-top:8px}
.doc-card .au{color:var(--dim);font-size:12px;margin-top:4px}
.doc-card .ql{font-size:13px;color:var(--dim);margin-top:6px;line-height:1.5}
.doc-card .ql strong{color:var(--txt);font-weight:600}
.doc-card .ops{display:flex;gap:12px;margin-top:8px;font-size:12px}
.doc-sec{border-top:2px solid var(--line);padding-top:18px;margin-top:28px}
.doc-sec-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.doc-sec-head h2{margin:0;border:0;padding:0;font-size:20px;color:var(--acc)}
.stage-todo{background:var(--panel);border:1px dashed var(--line);border-radius:10px;padding:14px 18px;margin:0 0 22px}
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
main.wide{max-width:1520px}
@media (max-width:1000px){.layout{grid-template-columns:1fr}nav{position:static;max-height:none}
.two{grid-template-columns:1fr}.pipe,.stagebar{grid-template-columns:repeat(3,1fr)}.exp-kv{grid-template-columns:1fr}main{padding:18px}}
"""


def page(title, nav, body, css=CSS, extra_css="", wide=False):
    mcls = ' class="wide"' if wide else ""
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><style>%s\n%s</style></head><body>'
            '<div class="layout"><nav>%s</nav><main%s>%s</main></div></body></html>'
            % (esc(title), css, extra_css, nav, mcls, body))


def load_prof_report(project, docs, out):
    """查找模型结构报告指向的（或 exps/**/prof/**/report.html）交互式 prof HTML，复制独立页并提取内嵌片段。作废的模型结构报告不参与选择。"""
    cand = None
    model_doc = next((d for d in docs if d["type"] == "模型结构报告" and not d.get("voided")), None)
    if model_doc:
        for pat in (r"`([^`\n]+report\.html)`", r"\(([^)\s]+report\.html)\)"):
            m = re.search(pat, model_doc["text"])
            if m and (project / m.group(1).strip()).is_file():
                cand = (project / m.group(1).strip()).resolve()
                break
    if cand is None:
        # 没有文档指向时，按基线目录从新到旧找，避免取到已作废的旧 prof
        bases = sorted((p for p in project.glob("exps/exp-base*") if p.is_dir()), key=exp_key, reverse=True)
        for b in bases:
            hits = sorted(b.glob("prof/**/report.html"))
            if hits:
                cand = hits[0].resolve()
                break
    if cand is None:
        hits = sorted(project.glob("exps/**/prof/**/report.html"))
        if hits:
            cand = hits[0].resolve()
    if cand is None:
        return None
    raw = read(cand)
    prof_dir = out / "prof"
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / "report.html").write_text(raw, encoding="utf-8")
    cm = re.search(r"/\*\s*PROF_CSS_START\s*\*/(.*?)/\*\s*PROF_CSS_END\s*\*/", raw, re.S)
    bm = re.search(r"<!--\s*PROF_BODY_START\s*-->(.*?)<!--\s*PROF_BODY_END\s*-->", raw, re.S)
    if not bm:
        bm = re.search(r'<div class="wrap">(.*?)</div>\s*</body>', raw, re.S)
    return {
        "path": cand,
        "src": cand.relative_to(project).as_posix(),
        "standalone": "prof/report.html",
        "css": cm.group(1).strip() if cm else "",
        "body": bm.group(1).strip() if bm else "",
    }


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
    for sub in ("docs", "exps", "stages", "prof"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    for old in (list(out.glob("*.html")) + list((out / "docs").glob("*.html"))
                + list((out / "exps").glob("*.html")) + list((out / "stages").glob("*.html"))
                + list((out / "prof").glob("*.html"))):
        old.unlink()

    warnings = []
    docs = load_docs(project, warnings)
    exps = load_exps(project, warnings)
    prof = load_prof_report(project, docs, out)
    proj_text, metrics, declared, budget, used_declared = load_project_card(project, docs, exps)
    statuses = stage_statuses(declared, derive_stages(project, docs, exps))
    plan_doc, plan_rows = load_plan(docs, exps)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    proj_title = strip_prefix(h1(proj_text), "") if proj_text else project.name
    pages = {d["src"].resolve(): d["page"] for d in docs}
    if prof:
        pages[prof["path"]] = prof["standalone"]
    for e in exps:  # 链接到实验卡或实验报告时，跳到实验页
        pages[(e["dir"] / "EXP.md").resolve()] = e["page"]
        pages[(e["dir"] / "RESULT.md").resolve()] = e["page"]
    goal = ""
    m = re.search(r"^一句话目标[:：]\s*(.*)$", proj_text, re.M)
    if m:
        goal = m.group(1).strip()
    stop_point = ""
    ms = re.search(r"^当前停止点[:：]\s*(.*)$", proj_text, re.M)
    if ms:
        sv = ms.group(1).strip()
        if sv and not sv.startswith(("无", "<", "—", "-")):
            stop_point = sv
    cur_round = 1
    mr = re.search(r"^当前轮次[:：]\s*(\d+)", proj_text, re.M)
    if mr:
        cur_round = max(1, int(mr.group(1)))

    bases = [e for e in exps if e["is_base"]]
    base = bases[-1] if bases else None
    exp_by_name = {e["name"]: e for e in exps}
    base_metrics = base["metrics"] if base else {}
    tuning_exps = [e for e in exps if not e["is_base"]]
    exp_doc = next((d for d in docs if d["type"] == "经验库"), None)
    used = sum(e["minutes"] for e in exps if e["minutes"] is not None)
    repro_open = [e for e in exps if e["repro"] and e["repro"][0] < e["repro"][1]]
    all_rounds = {cur_round} | {d["round"] for d in docs} | {e["round"] for e in exps}
    multi_round = len(all_rounds) > 1 or max(all_rounds, default=1) > 1

    def rtag(r):
        return ('<span class="badge b-info">R%d</span> ' % r) if multi_round else ""

    def rprefix(r):
        return ("R%d · " % r) if multi_round else ""

    def stage_docs(k):
        """按阶段动态归集文档，不写死任何 FO；多轮时最新轮次排最前。"""
        stage_name = dict(STAGES)[k]
        order = {
            0: ["需求确认单"],
            2: ["SE点评与实验计划", "模型结构报告", "分析报告"],
            4: ["验收报告", "调优方案"],
            5: ["最终报告", "交接文档"],
        }.get(k, [])
        wanted = set(STAGE_DOCS.get(k, []))
        picked = [d for d in docs if d["type"] in wanted or d["header"].get("阶段") == stage_name]
        picked.sort(key=lambda d: (-d["round"], order.index(d["type"]) if d["type"] in order else len(order),
                                   d["voided"], d["title"]))
        return picked

    staged_pages = {d["page"] for k, _ in STAGES for d in stage_docs(k)}
    global_docs = [d for d in docs if d["page"] not in staged_pages]
    doc_stage_map = {d["page"]: (k, name) for k, name in STAGES for d in stage_docs(k)}

    def stage_nav_children(k):
        if k == 1:
            return [(("%s基线（%s）" % (rprefix(b["round"]), b["name"])), b["page"], b["title"])
                    for b in sorted(bases, key=lambda x: -x["round"])]
        if k == 3:
            return [(("%s%s" % (rprefix(e["round"]), e["name"])), e["page"], e["title"]) for e in tuning_exps]
        return [(("%s%s" % (rprefix(d["round"]), d["title"])), d["page"], d["title"]) for d in stage_docs(k)]

    def nav(active):
        o = ['<div class="brand">%s</div><div class="sub">生成于 %s</div>' % (esc(proj_title), now),
             "<h2>总览</h2>",
             '<a class="%s" href="%s">进度首页</a>' % ("here" if active == "index.html" else "", rel("index.html", active))]
        for d in global_docs:
            label = "项目卡" if d["type"] == "项目卡" else d["title"]
            o.append('<a class="%s" href="%s" title="%s">%s</a>'
                     % ("here" if d["page"] == active else "", rel(d["page"], active), esc(d["title"]), esc(label)))
        o.append("<h2>按阶段</h2>")
        for k, name in STAGES:
            sp = "stages/%d.html" % k
            st = statuses.get(k, "未开始")
            dcls = {"完成": "done", "进行中": "doing", "暂停": "pause"}.get(st, "")
            dot = '<span class="dot %s" title="%s"></span>' % (dcls, esc(st))
            children = stage_nav_children(k)
            if children:
                o.append('<details class="nav-grp" open><summary class="nav-st">'
                         '<a class="%s" href="%s">阶段 %d %s</a>%s</summary><div class="nav-sub">'
                         % ("here" if sp == active else "", rel(sp, active), k, name, dot))
                for label, pg, tip in children:
                    o.append('<a class="%s" href="%s" title="%s">%s</a>'
                             % ("here" if pg == active else "", rel(pg, active), esc(tip), esc(label)))
                o.append("</div></details>")
            else:
                o.append('<a class="nav-empty %s" href="%s"><span style="flex:1">阶段 %d %s</span>%s</a>'
                         % ("here" if sp == active else "", rel(sp, active), k, name, dot))
        return "".join(o)

    def prof_pane(active, anchor_id="prof-tree"):
        if not prof or not prof["body"]:
            return ""
        return ('<section id="%s" class="md-pane"><div class="md-pane-head">'
                '<span class="title">交互式模型结构 × 执行序 × 算子耗时树表</span>'
                '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">'
                '<span class="src">%s</span>'
                '<a href="%s" style="font-size:12px" target="_blank">独立全屏打开 →</a>'
                '</div></div>%s</section>'
                % (anchor_id, esc(prof["src"]), rel(prof["standalone"], active), prof["body"]))

    # ---- 文档页（单 MD 纯渲染；模型结构报告页同时内嵌交互式 prof 树表） ----
    for d in docs:
        st = d["header"].get("状态", "")
        src_rel = d["src"].resolve().relative_to(project).as_posix()
        md_html = render_md(d["text"], make_link_fn(project, d["src"].parent, d["page"], pages))
        foot = ('<div class="foot">源文件：<code>%s</code> · 状态：%s · 由 web.py 渲染，请直接编辑原 Markdown</div>'
                % (esc(src_rel), esc(st) or "未填"))
        if d["type"] == "模型结构报告" and prof and prof["body"]:
            tabs = ('<div class="md-tabs">'
                    '<a class="md-tab" href="#prof-tree">交互式算子耗时树表</a>'
                    '<a class="md-tab" href="#model-md">模型结构报告（Markdown）</a>'
                    '<a class="md-tab" href="%s" target="_blank">独立全屏打开 Prof →</a></div>'
                    % rel(prof["standalone"], d["page"]))
            body = tabs + prof_pane(d["page"]) + '<section id="model-md" class="md-pane">' + md_html + '</section>' + foot
            (out / d["page"]).write_text(page(d["title"], nav(d["page"]), body, extra_css=prof["css"], wide=True), encoding="utf-8")
        else:
            (out / d["page"]).write_text(page(d["title"], nav(d["page"]), md_html + foot), encoding="utf-8")

    # ---- 实验页（多 MD 按排布渲染：左栏 EXP.md，右栏 RESULT.md，其余 *.md 接在下方） ----
    key_name = {"ttft_ms": "TTFT (ms)", "tpot_ms": "TPOT (ms)", "qps_per_card": "单卡 QPS", "qps": "QPS",
                "throughput_tok_s": "输出吞吐 (tok/s)", "apc_pct": "prefix cache 命中率 (%)",
                "mtp_pct": "MTP 接受率 (%)", "mem_peak_gb": "峰值显存 (GB)"}
    key_name.update({x["key"]: x["name"] for x in metrics if x["key"]})

    def md_pane(title, src_path, md_text, active, anchor_id=None, standalone=None, extra_meta=""):
        src_rel = src_path.resolve().relative_to(project).as_posix()
        body_md = re.sub(r"^\s*#\s+.*\n?", "", md_text, count=1, flags=re.M)
        rendered = render_md(body_md, make_link_fn(project, src_path.parent, active, pages))
        right = []
        if extra_meta:
            right.append(extra_meta)
        right.append('<span class="src">%s</span>' % esc(src_rel))
        if standalone:
            right.append('<a href="%s" style="font-size:12px">独立打开 →</a>' % rel(standalone, active))
        aid = ' id="%s"' % anchor_id if anchor_id else ""
        return ('<section%s class="md-pane"><div class="md-pane-head"><span class="title">%s</span>'
                '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">%s</div></div>%s</section>'
                % (aid, esc(title), "".join(right), rendered))

    for e in exps:
        h = e["header"]
        is_base = e["is_base"]
        est = num(h.get("预计机时"))
        est_s = "（预计 %s）" % fmt(est) if est is not None else ""
        r_meta = ("%s" % rtag(e["round"])) if multi_round else ""
        base_meta = (" · 对照 <code>%s</code>" % esc(e["baseline"])) if (not is_base and e["baseline"] != "exp-base") else ""
        if is_base and not e["exp"]:
            head = ("<h1>%s</h1><div class='meta'>%s作者：%s · 状态 %s · 报告判定 %s · 机时 %s 分钟</div>") % (
                esc(e["title"]), r_meta, esc(h.get("作者", "测试")), badge(h.get("状态")),
                badge(h.get("判定")), fmt(e["minutes"]))
            body = head + (md_pane("基线实验报告", e["dir"] / "RESULT.md", e["res"], e["page"])
                           if e["res"] else "<p class='muted'>没有实验报告。</p>")
        else:
            head = ("<h1>%s</h1><div class='meta'>%sFO：%s%s · 状态 %s · SE 审核 %s · 报告判定 %s · 偏差归因 %s · "
                    "机时 %s 分钟%s</div>") % (
                esc(e["title"]), r_meta, esc(h.get("FO", "—")), base_meta, badge(h.get("状态")), badge(h.get("审核")),
                badge("待填" if e["scaffold"] else h.get("判定")), badge(h.get("偏差归因")), fmt(e["minutes"]), est_s)
            if e["scaffold"]:
                head += ("<div class='stage-todo' style='margin:0 0 16px'><strong>报告还是模板骨架，未填写</strong>"
                         "<p class='muted'>实验卡与实验报告都是模板原样。测完再把结果填进 RESULT.md。</p></div>")
            left = md_pane("实验卡", e["dir"] / "EXP.md", e["exp"], e["page"]) if e["exp"] else "<div class='md-pane muted'>没有 EXP.md</div>"
            right = md_pane("实验报告", e["dir"] / "RESULT.md", e["res"], e["page"]) if e["res"] else "<div class='md-pane muted'>没有 RESULT.md</div>"
            body = head + '<div class="two">' + left + right + "</div>"
        for ep_extra, txt_extra in e["extras"]:
            body += md_pane(h1(txt_extra) or ep_extra.stem, ep_extra, txt_extra, e["page"])
        (out / e["page"]).write_text(page(e["title"], nav(e["page"]), body), encoding="utf-8")

    # ---- 共用渲染块：阶段条、柱状图、展开实验卡片 ----
    def stage_hint(k):
        if k == 1:
            return "基线实测与 prof" if base else "待采基线"
        if k == 3:
            if plan_rows:
                done = sum(1 for p in plan_rows if p["state"] == "完成")
                doing = sum(1 for p in plan_rows if p["state"] == "进行中")
                return "计划 %d · 完成 %d · 进行中 %d" % (len(plan_rows), done, doing)
            return ("%d 个独立实验" % len(tuning_exps)) if tuning_exps else "待做实验"
        ds = stage_docs(k)
        if not ds:
            return "待产出"
        if len(ds) == 1:
            return ds[0]["title"]
        return "%d 份报告" % len(ds)

    def pipe_html(active, current=None):
        cls_wrap = "pipe" if current is None else "stagebar"
        out_p = ['<div class="%s">' % cls_wrap]
        for k, name in STAGES:
            s = statuses.get(k, "未开始")
            cls = {"完成": "done", "进行中": "doing", "暂停": "pause"}.get(s, "")
            here = " here" if current == k else ""
            href = rel("stages/%d.html" % k, active)
            out_p.append('<a class="stage %s%s" href="%s"><div class="n">阶段 %d</div><div class="t">%s</div>'
                         '<div class="s">%s</div><div class="c">%s</div></a>'
                         % (cls, here, href, k, name, badge(s), esc(stage_hint(k))))
        out_p.append("</div>")
        return "".join(out_p)

    def render_plan(active):
        """实验计划一张简明进度表：一行一个实验，够看清进展，细节点进实验页。"""
        if not plan_rows:
            return ("<p class='muted'>SE 点评里还没有实验计划表（`reports/SE点评与实验计划.md` 第 1 节）。</p>")
        done = sum(1 for p in plan_rows if p["state"] == "完成")
        doing = sum(1 for p in plan_rows if p["state"] == "进行中")
        todo = len(plan_rows) - done - doing
        est_sum = sum(p["est"] or 0 for p in plan_rows)
        used_sum = sum(p["used"] or 0 for p in plan_rows)
        src = ""
        if plan_doc:
            pg = pages.get(plan_doc["src"].resolve())
            src = ("来源：<a href='%s'>%s</a>。" % (rel(pg, active), esc(plan_doc["title"]))) if pg else ""
        base_link = ""
        if base:
            base_link = "基线：<a href='%s'>%s</a>。" % (rel(base["page"], active), esc(base["name"]))
        head = ("<p class='muted'>共 %d 项：完成 %d，进行中 %d，未开始 %d。计划占卡机时 %s 分钟，已用 %s 分钟。%s%s</p>"
                % (len(plan_rows), done, doing, todo, fmt(est_sum), fmt(used_sum), base_link, src))
        t = ["<div class='tbl'><table><thead><tr><th>编号</th><th>目标</th><th>FO</th>"
             "<th>状态</th><th>结果</th><th>机时（计划 / 已用）</th></tr></thead><tbody>"]
        for p in plan_rows:
            e = p["exp"]
            no = ("<a href='%s'>%s</a>" % (rel(e["page"], active), esc(p["no"]))) if e else esc(p["no"])
            aim = p["aim"] or (e["title"] if e else "")
            est_txt = p["est_raw"] or "—"
            if est_txt != "—" and not re.search(r"(分钟|min)", est_txt):
                est_txt += " 分钟"
            used_txt = ("%s 分钟" % fmt(p["used"])) if p["used"] is not None else "—"
            if e and e["res"] and not e.get("scaffold"):
                res = badge(e["header"].get("判定"))
                if e["verdict"]:
                    res += " " + esc(e["verdict"])
            elif e:
                res = "<span class='muted'>已建目录，报告未填</span>"
            else:
                res = "<span class='muted'>—</span>"
            t.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                     % (no, esc(aim), esc(p["fo"]), badge(p["state"]), res,
                        "%s / %s" % (esc(est_txt), used_txt)))
        t.append("</tbody></table></div>")
        planned = {p["key"] for p in plan_rows}
        loose = [e for e in exps if not e["is_base"] and not any(e["name"].lower().startswith(k) for k in planned)]
        if loose:
            t.append("<p class='muted'>另有 %d 个不在计划里的实验目录，也已计入上表的实验详情：%s</p>"
                     % (len(loose), "、".join("<a href='%s'>%s</a>" % (rel(e["page"], active), esc(e["name"])) for e in loose)))
        return head + "".join(t)

    def render_charts():
        chart_specs = [x for x in metrics if x["key"]]
        seen_keys = {x["key"] for x in chart_specs}
        if "mtp_pct" not in seen_keys and any(e["metrics"].get("mtp_pct") is not None for e in exps):
            chart_specs.append({"name": key_name["mtp_pct"], "key": "mtp_pct", "target": None})
        if not chart_specs:
            return "<p class='muted'>项目卡的目标表填了“键”之后，这里会出现柱状图对比。</p>"
        c = ["<div class='legend'><span><i class='sw' style='background:var(--info)'></i>基线</span>"
             "<span><i class='sw' style='background:var(--acc)'></i>独立实验</span>"
             "<span><i class='sw-line'></i>目标值</span></div><div class='charts'>"]
        for x in chart_specs:
            pts = []
            for e in exps:
                if e["is_base"]:
                    lab = ("基线-R%d" % e["round"]) if (multi_round and e["round"] > 1) else "基线"
                else:
                    short = re.sub(r"_\d{8}.*$", "", e["name"])
                    lab = ("R%d·%s" % (e["round"], short)) if multi_round else short
                pts.append((lab, e["metrics"].get(x["key"]), e["is_base"]))
            c.append("<div class='chart-box'><div class='t'>%s</div>%s</div>" % (esc(x["name"]), bar_chart(pts, x["target"])))
        c.append("</div>")
        return "".join(c)

    def render_exp_cards(items, active):
        """每个实验一张详情卡片，点进去看实验卡与实验报告的完整 Markdown。"""
        if not items:
            return "<p class='muted'>还没有实验。用 scripts/new_exp.py 建实验目录。</p>"
        c = ["<div class='exp-list'>"]
        for e in items:
            h = e["header"]
            is_base = e["is_base"]
            href = rel(e["page"], active)
            title_html = "%s<span class='exp-id'>%s</span>%s" % (
                rtag(e["round"]), esc(e["name"]),
                (" · " + esc(e["title"])) if e["title"] != e["name"] else "")
            # 卡片刻意不重复进度表里已有的 FO、判定、机时，只补表里没有的细节
            if is_base:
                meta = ["<span>作者：%s</span>" % esc(h.get("作者", "测试")),
                        "<span>报告判定 %s</span>" % badge(h.get("判定")),
                        "<span>机时 %s 分钟</span>" % fmt(e["minutes"])]
            else:
                meta = []
                if e["baseline"] != "exp-base":
                    meta.append("<span>对照 <code>%s</code></span>" % esc(e["baseline"]))
                meta.append("<span>实验卡审核 %s</span>" % badge(h.get("审核")))
                meta.append("<span>偏差归因 %s</span>" % badge(h.get("偏差归因")))
            if e["repro"]:
                done, total = e["repro"]
                meta.append("<span>复现 <span class='badge %s'>%d/%d</span></span>"
                            % ("b-ok" if done == total else "b-warn", done, total))
            kv_items = []
            if not is_base and e["aim"]:
                kv_items.append("<dt>目的</dt><dd>%s</dd>" % esc(e["aim"]))
            if not is_base and e["verdict"]:
                kv_items.append("<dt>SE 结论</dt><dd>%s</dd>" % esc(e["verdict"] + ("。" + e["opinion"] if e["opinion"] else "")))
            kv_html = "<dl class='exp-kv'>%s</dl>" % "".join(kv_items) if kv_items else ""
            m_html = ""
            if e["metrics"]:
                if is_base:
                    mrows = ["<tr><td>%s</td><td>%s</td></tr>" % (esc(key_name.get(k, k)), fmt(v))
                             for k, v in e["metrics"].items()]
                    m_html = ("<div class='tbl'><table><thead><tr><th>指标</th><th>基线实测</th></tr></thead>"
                              "<tbody>" + "".join(mrows) + "</tbody></table></div>")
                else:
                    ref_exp = exp_by_name.get(e["baseline"], base)
                    ref_metrics = ref_exp["metrics"] if ref_exp else base_metrics
                    ref_label = "基线" if (not ref_exp or ref_exp["name"] == "exp-base") else (
                        "对照(" + re.sub(r"_\d{8}.*$", "", ref_exp["name"]) + ")")
                    mrows = []
                    for k, v in e["metrics"].items():
                        bv, ex = ref_metrics.get(k), e["expect"].get(k)
                        if k.endswith("_pct"):
                            rel_b = ("%+.1f pp" % (v - bv)) if (v is not None and bv is not None) else "—"
                            rel_e = ("%+.1f pp" % (v - ex)) if (v is not None and ex is not None) else "—"
                        else:
                            rel_b, rel_e = sf(pct(v, bv)), sf(pct(v, ex))
                        mrows.append("<tr><td>%s</td><td>%s</td><td class='hl'>%s</td><td class='hl'>%s</td><td>%s</td><td>%s</td></tr>" % (
                            esc(key_name.get(k, k)), fmt(bv), fmt(ex), fmt(v), rel_b, rel_e))
                    m_html = (("<div class='tbl'><table class='cmp'><thead><tr><th>指标</th><th>%s</th>"
                               "<th class='hl'>预期</th><th class='hl'>实际</th><th>相对%s</th><th>相对预期</th></tr></thead>"
                               "<tbody>") % (esc(ref_label), esc(ref_label))) + "".join(mrows) + "</tbody></table></div>"
            c.append("<article class='exp-card'>"
                     "<div class='exp-head'><a class='exp-title' href='%s'>%s</a>"
                     "<a class='exp-enter' href='%s'>进入实验页 →</a></div>"
                     "<div class='exp-meta'>%s</div>%s%s</article>"
                     % (href, title_html, href, "".join(meta), kv_html, m_html))
        c.append("</div>")
        return "".join(c)

    def render_stage_doc_blocks(ds, active):
        """按排布直接渲染该阶段的多个 Markdown（多份时顶部提供锚点跳转条，最新轮次优先）。"""
        out_s = []
        if len(ds) > 1:
            out_s.append("<div class='md-tabs'>")
            for idx_d, d in enumerate(ds, 1):
                out_s.append("<a class='md-tab' href='#doc-%d'>%s<span>%s</span>%s</a>"
                             % (idx_d, rtag(d["round"]), esc(d["title"]), badge(d["header"].get("状态"))))
            out_s.append("</div>")
        for idx_d, d in enumerate(ds, 1):
            h = d["header"]
            meta = "%s%s <span class='muted' style='font-size:12px'>%s · %s</span>" % (
                rtag(d["round"]), badge(h.get("状态")), esc(h.get("作者", "—")), esc(h.get("日期", "—")))
            out_s.append(md_pane(d["title"], d["src"], d["text"], active,
                                 anchor_id="doc-%d" % idx_d, standalone=d["page"], extra_meta=meta))
        return "".join(out_s)

    # ---- 六个阶段页 ----
    for k, name in STAGES:
        sp = "stages/%d.html" % k
        st = statuses.get(k, "未开始")
        sb = [pipe_html(sp, k),
              "<div class='stage-head'><div class='path'>阶段 %d · %s &nbsp; %s</div>"
              "<div class='meta' style='margin:6px 0 0'>%s</div></div>" % (k, name, badge(st), esc(STAGE_DESC[k]))]
        if k == 0:
            ds = stage_docs(0)
            if ds:
                sb.append(render_stage_doc_blocks(ds, sp))
            else:
                sb.append("<div class='stage-todo'><strong>本阶段尚未产出文档</strong><p class='muted'>应产出：%s</p></div>" % esc(STAGE_EXPECT[k]))
        elif k == 1:
            if bases:
                for b_exp in sorted(bases, key=lambda x: -x["round"]):
                    if not b_exp["res"]:
                        continue
                    meta = "%s%s <span class='muted' style='font-size:12px'>机时 %s 分钟</span>" % (
                        rtag(b_exp["round"]), badge(b_exp["header"].get("判定")), fmt(b_exp["minutes"]))
                    sb.append(md_pane("基线实验报告（%s）" % b_exp["name"] if len(bases) > 1 else "基线实验报告",
                                      b_exp["dir"] / "RESULT.md", b_exp["res"], sp,
                                      standalone=b_exp["page"], extra_meta=meta))
            else:
                sb.append("<div class='stage-todo'><strong>本阶段尚未采集基线</strong><p class='muted'>应产出：%s</p></div>" % esc(STAGE_EXPECT[k]))
        elif k == 2:
            ds = stage_docs(2)
            if ds:
                tabs_html = ["<div class='md-tabs'>"]
                for idx_d, d in enumerate(ds, 1):
                    tabs_html.append("<a class='md-tab' href='#doc-%d'>%s<span>%s</span>%s</a>"
                                     % (idx_d, rtag(d["round"]), esc(d["title"]), badge(d["header"].get("状态"))))
                if prof and prof["body"]:
                    tabs_html.append("<a class='md-tab' href='#prof-tree'><span>Prof 交互树表</span>%s</a>" % badge("有效"))
                    tabs_html.append("<a class='md-tab' href='%s' target='_blank'>独立全屏打开 Prof →</a>" % rel(prof["standalone"], sp))
                tabs_html.append("</div>")
                sb.append("".join(tabs_html))
                inserted_prof = False
                for idx_d, d in enumerate(ds, 1):
                    h = d["header"]
                    meta = "%s%s <span class='muted' style='font-size:12px'>%s · %s</span>" % (
                        rtag(d["round"]), badge(h.get("状态")), esc(h.get("作者", "—")), esc(h.get("日期", "—")))
                    sb.append(md_pane(d["title"], d["src"], d["text"], sp,
                                      anchor_id="doc-%d" % idx_d, standalone=d["page"], extra_meta=meta))
                    if d["type"] == "模型结构报告" and prof and prof["body"] and not inserted_prof:
                        sb.append(prof_pane(sp))
                        inserted_prof = True
                if not inserted_prof and prof and prof["body"]:
                    sb.append(prof_pane(sp))
            else:
                sb.append("<div class='stage-todo'><strong>本阶段尚未产出分析报告</strong><p class='muted'>应产出：%s</p></div>" % esc(STAGE_EXPECT[k]))
        elif k == 3:
            sb.append("<h2>实验计划与进度</h2>" + render_plan(sp))
            sb.append("<h2>实验详情（%d 个）</h2>" % len(tuning_exps) + render_exp_cards(tuning_exps, sp))
            sb.append("<h2>各实验指标对比</h2>" + render_charts())
            if exp_doc:
                ec = len(re.findall(r"^##\s+E-", exp_doc["text"], re.M))
                ev = len(re.findall(r"^- 状态[:：]\s*有效", exp_doc["text"], re.M))
                sb.append("<div class='stage-head' style='border-left-color:var(--good);margin-top:18px'>"
                          "<strong>经验库</strong>：共 %d 条（有效 %d 条），记录理论与实际偏差的修正认识。 &nbsp; "
                          "<a href='%s'>查看经验库 →</a></div>" % (ec, ev, rel(exp_doc["page"], sp)))
            if base:
                sb.append("<p class='muted'>基线对照数据见 <a href='%s'>阶段 1 · 基线</a>。</p>" % rel("stages/1.html", sp))
        else:
            ds = stage_docs(k)
            if ds:
                sb.append(render_stage_doc_blocks(ds, sp))
            else:
                cur_k = next((sk for sk, _ in STAGES if statuses.get(sk) == "进行中"), None)
                cur_s = ("<p class='muted'>当前进度在 <a href='%s'>阶段 %d · %s</a>。</p>"
                         % (rel("stages/%d.html" % cur_k, sp), cur_k, dict(STAGES)[cur_k])) if cur_k is not None else ""
                sb.append("<div class='stage-todo'><strong>本阶段尚未开始</strong><p class='muted'>应产出：%s</p>%s</div>"
                          % (esc(STAGE_EXPECT[k]), cur_s))
        use_prof = (k == 2 and prof and prof["body"])
        (out / sp).write_text(
            page("阶段 %d %s · %s" % (k, name, proj_title), nav(sp), "".join(sb),
                 extra_css=prof["css"] if use_prof else "", wide=bool(use_prof)),
            encoding="utf-8")

    # ---- 首页 ----
    r_banner = (' <span class="badge b-info">当前第 %d 轮</span>' % max(all_rounds)) if multi_round else ""
    b = ["<h1>%s%s</h1><div class='meta'>%s</div>" % (esc(proj_title), r_banner, esc(goal) or "项目卡里还没写一句话目标")]
    b.append(pipe_html("index.html"))
    if stop_point:
        b.append("<div class='stage-head' style='margin-top:12px'><strong>当前停止点</strong> &nbsp; %s</div>" % esc(stop_point))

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

    b.append("<h2>实验计划与进度</h2>" + render_plan("index.html"))
    b.append("<h2>实验详情（%d 个）</h2>" % len(exps) + render_exp_cards(exps, "index.html"))
    b.append("<h2>各实验指标对比</h2>" + render_charts())

    b.append("<h2>文档</h2>")
    if docs:
        b.append("<table><thead><tr><th>阶段</th><th>文档</th><th>类型</th><th>状态</th><th>作者</th><th>日期</th></tr></thead><tbody>")
        for d in docs:
            h = d["header"]
            st_info = doc_stage_map.get(d["page"])
            st_cell = ("<a href='stages/%d.html'>阶段 %d %s</a>" % (st_info[0], st_info[0], st_info[1])) if st_info else "全程"
            b.append("<tr><td>%s</td><td>%s<a href='%s'>%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                st_cell, rtag(d["round"]), d["page"], esc(d["title"]), esc(d["type"]), badge(h.get("状态")), esc(h.get("作者", "—")), esc(h.get("日期", "—"))))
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
