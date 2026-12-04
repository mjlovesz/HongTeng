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
    4: "调优方案、最终实验与验收报告。",
    5: "最终报告与交接文档。",
}
STAGE_EXPECT = {
    0: "reports/需求确认单.md",
    1: "当前基线目录的 RESULT.md（首次是 exps/exp-base/，重测后是 exps/exp-base-vN/）",
    2: "reports/模型结构报告.md、各 FO 的 reports/分析报告_<FO>.md、reports/SE点评与实验计划.md",
    3: "exps/expN_YYYYMMDD_主题/ 下的 EXP.md 与 RESULT.md",
    4: "reports/调优方案.md、exps/exp-final/、reports/验收报告.md",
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
    """取以“label：”开头的那一行，返回冒号后面的内容。值是空的返回空串，不跨行去取下一行。"""
    m = re.search(r"^[ \t]*(?:[-*+][ \t]*)?" + re.escape(label) + r"[ \t]*[：:][ \t]*(.+)$", text or "", re.M)
    v = m.group(1).strip() if m else ""
    return "" if "<" in v else v  # 尖括号占位符（如“<谁裁定>”）等于没填


SCAFFOLD_MARKERS = ("由 SE 填写", "<一句话标题>", "<一句话目标>", "<一句话，能被数据回答>",
                    "<FO 名>", "<显示名>", "<项目名>", "YYYY-MM-DD", "<方向>")


def strip_comments(text):
    """去掉 HTML 注释所在的行，注释可以跨行。模板的填写说明都写在注释里，渲染和判断是否未填时都不算正文。"""
    out, in_comment = [], False
    for l in (text or "").splitlines():
        if in_comment:
            if "-->" in l:
                in_comment = False
            continue
        if l.strip().startswith("<!--"):
            in_comment = "-->" not in l
            continue
        out.append(l)
    return "\n".join(out)


def is_hint(text):
    """正文里有没有模板留下的提示句（标记词）。逐行过滤正文只用这一个：尖括号规则会误伤 <br>、a < b and c > d 这类正文行。"""
    return any(m in (text or "") for m in SCAFFOLD_MARKERS)


def has_placeholder(text):
    """正文里有没有残留的尖括号占位符，如“<改哪里，做什么>”“<做了什么实验，提升了多少>”。只认含中文的内容：
    <br>、a < b and c > d、Markdown 自动链接都是正常正文。"""
    return any(re.search(r"[\u4e00-\u9fff]", m.group(1))
               for m in re.finditer(r"<([^<>\n]{1,60})>", strip_comments(text or "")))


def placeholder_only(s):
    """这一行或这个单元格是不是只有一个占位符（如“<结论>”），没有别的内容。"""
    return bool(re.fullmatch(r"[^<>\n]*<[^<>\n]+>[\s。.，,；;]*", (s or "").strip()))


def is_scaffold(text, title=""):
    """文档是否还是未填的模板脚手架：标题是尖括号占位，或正文留着模板提示句或尖括号占位符。注释里的说明不算。
    只用来判断整份文档。过滤正文行用 is_hint。"""
    if title and ("<" in title or "一句话标题" in title):
        return True
    return is_hint(strip_comments(text)) or has_placeholder(text)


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
    rest = strip_comments(text[m.end():])
    n = re.search(r"^#{2,6}[ \t]+", rest, re.M)
    sec = rest[:n.start()] if n else rest
    verdicts, notes, lines, i = [], [], sec.splitlines(), 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|") and i + 1 < len(lines) and is_sep(lines[i + 1]):
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                r = split_row(lines[j])
                if r and r[0] and r[0] not in ("—", "-") and not is_hint(r[0]) and not placeholder_only(r[0]):
                    verdicts.append(r[0])
                j += 1
            i = j
            continue
        if s and not is_hint(s) and not placeholder_only(s):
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


def row_value(text, label):
    """正文所有表格里，第一列等于 label 的那一行，返回它的第二列。没填或还是尖括号占位符时返回空串。"""
    for _, rows in parse_tables(strip_comments(text or "").splitlines()):
        for r in rows:
            if r and r[0].strip() == label:
                v = r[1].strip() if len(r) > 1 else ""
                return "" if ("<" in v or not v) else v
    return ""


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

    HTML 注释（模板的填写说明，可以跨行）不渲染。模板留下的提示句（“由 SE 填写……”“YYYY-MM-DD”等）不渲染。
    别的正文行原样渲染：含 <br>、比较符号、自动链接的行都是正常内容，不能丢。
    """
    lines = [l for l in strip_comments(text).splitlines()
             if l.strip().startswith("|") or not is_hint(l)]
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
    ok = {"完成", "通过", "有效", "采纳", "一致", "达标", "达成", "已出结果"}
    warn = {"进行中", "待审", "草稿", "未归因", "未验证", "待定", "退回", "暂停", "实践问题", "未达成", "待填",
            "上机中", "卡待审", "本轮关闭", "延期", "中止"}
    bad = {"作废", "无效", "不通过", "不采纳", "永久关闭"}
    info = {"理论问题", "待上机"}
    cls = "b-ok" if t in ok else "b-warn" if t in warn else "b-bad" if t in bad else "b-info" if t in info else "b-dim"
    return '<span class="badge %s">%s</span>' % (cls, esc(t) if t else "未填")


def prio_rank(s):
    """解析优先级排序键，支持 P0/P1/P2、高/中/低、1/2/3。数字越小越优先。"""
    t = (s or "").strip()
    if not t or t in ("—", "-"):
        return (99, 999)
    mp = re.search(r"P\s*(\d+)", t, re.I)
    if mp:
        return (0, int(mp.group(1)))
    for k, word in enumerate(("高", "中", "低")):
        if word in t:
            return (0, k)
    mn = re.match(r"^(\d+)$", t)
    if mn:
        return (1, int(mn.group(1)))
    return (98, 999)


def prio_badge(s):
    t = (s or "").strip()
    if not t or t in ("—", "-"):
        return "<span class='muted'>—</span>"
    grp, val = prio_rank(t)
    if (grp == 0 and val == 0) or (grp == 1 and val == 1):
        cls = "b-warn"
    elif (grp == 0 and val == 1) or (grp == 1 and val == 2):
        cls = "b-info"
    else:
        cls = "b-dim"
    return '<span class="badge %s">%s</span>' % (cls, esc(t))


def bar_chart(points, target=None, w=560, h=196):
    """points: [(标签, 数值或 None, 是否基线[, 是否最终实验])]。各实验相互独立，用柱状图对比，带目标虚线。"""
    vals = [pt[1] for pt in points if pt[1] is not None]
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
    for i, pt in enumerate(points):
        lab, v, is_base = pt[:3]
        is_final = len(pt) > 3 and pt[3]
        cx = L + slot * (i + 0.5)
        o.append('<text x="%.1f" y="%d" class="ax">%s</text>' % (cx, h - 12, esc(lab)))
        if v is not None:
            y = Y(v)
            bh = max(4.0, base_y - y)
            by = base_y - bh
            fill = "var(--info)" if is_base else ("var(--good)" if is_final else "var(--acc)")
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


def human_size(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1024.0 / 1024.0)


ART_TEXT_EXT = {".md", ".txt", ".sh", ".py", ".json", ".yaml", ".yml", ".ini", ".cfg", ".conf",
                ".csv", ".patch", ".diff", ".log", ".toml"}
ART_MAX_BYTES = 96 * 1024  # 单个文本文件内嵌预览的上限，超过只列文件名

# 内嵌预览前遮蔽的凭据样式。只是兜底：凭据本来就不该写进实验目录的任何文件。
SECRET_MASK = "【已脱敏】"
SECRET_KV = re.compile(r"(?i)\b([A-Za-z0-9_]*(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|"
                       r"secret[_-]?key)[A-Za-z0-9_]*[ \t]*[=:][ \t]*)([\"']?)([^\s\"',;]+)")
SECRET_AKSK = re.compile(r"(?i)(?<![A-Za-z0-9_])(ak|sk)([ \t]*=[ \t]*)([^\s\"',;]+)")
SECRET_AUTH = re.compile(r"(?i)\b(authorization[ \t]*[=:][ \t]*)(?:bearer|basic)?[ \t]*[^\s\"',;]+")
SECRET_URL = re.compile(r"\b(https?://)[^/\s:@]+:[^/\s@]+@")
SECRET_FLAG = re.compile(r"(?i)(--(?:password|passwd|token|api[_-]?key|secret|access[_-]?key)[ \t]+)([^\s\-][^\s\"',;]*)")
SECRET_TOKEN = re.compile(r"\b(?:sk|ghp|github_pat|glpat|xox[abp])[-_][A-Za-z0-9_-]{12,}")
SECRET_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def looks_secret(v):
    """值像凭据才遮蔽：长度不小于 8，含数字，而且不是纯数字。
    不含数字的值多是变量引用、表达式或路径（${API_KEY}、args.api_key、/path/to/tokenizer），不遮。"""
    return len(v) >= 8 and re.search(r"\d", v) is not None and not re.fullmatch(r"[\d.\-+_]+", v)


def mask_secrets(text):
    """把文本里常见的口令、令牌、私钥换成遮蔽标记。"""
    t = SECRET_AUTH.sub(lambda m: m.group(1) + SECRET_MASK, text)
    t = SECRET_KV.sub(lambda m: m.group(1) + (SECRET_MASK if looks_secret(m.group(3)) else m.group(2) + m.group(3)), t)
    t = SECRET_AKSK.sub(lambda m: m.group(1) + m.group(2) + (SECRET_MASK if looks_secret(m.group(3)) else m.group(3)), t)
    t = SECRET_FLAG.sub(lambda m: m.group(1) + (SECRET_MASK if looks_secret(m.group(2)) else m.group(2)), t)
    t = SECRET_URL.sub(lambda m: m.group(1) + SECRET_MASK + "@", t)
    t = SECRET_TOKEN.sub(SECRET_MASK, t)
    return SECRET_PEM.sub(SECRET_MASK, t)


def artifact_html(exp_dir, project=None, warnings=None):
    """把实验目录里的文件整理成一页产物清单：脚本、环境快照、prof、原始数据、日志。

    文本文件直接内嵌预览（大的只列清单），内嵌前遮蔽常见的凭据；二进制和大文件只列路径与大小。
    目录按相对项目目录的路径显示，换机器重新生成页面不变。
    """
    files = []
    for p in sorted(exp_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(exp_dir).as_posix()
        if rel in ("EXP.md", "RESULT.md") or p.name in (".gitkeep", ".DS_Store"):
            continue  # 这两个已经在实验页上渲染；占位文件不列
        files.append((rel, p, p.stat().st_size))
    shown = ""
    try:
        shown = exp_dir.relative_to(project).as_posix() if project else exp_dir.as_posix()
    except ValueError:
        shown = exp_dir.as_posix()
    groups = [
        ("cmd", "启动命令与脚本", lambda r: r.startswith("cmd/")),
        ("prof", "Prof 数据与解析", lambda r: r.startswith(("prof/", "hostprof/"))),
        ("data", "原始数据与结果", lambda r: r.startswith(("aiperf/", "result/"))),
        ("parse", "解析中间产物", lambda r: r.startswith("parse/")),
        ("log", "日志", lambda r: r.startswith("log/")),
        ("other", "其他文件", lambda r: True),
    ]
    o = ['<p class="muted">目录：<code>%s</code>。文本文件直接在本页展开，常见的口令和令牌在展开前已遮蔽；'
         '大文件和二进制只列清单。</p>' % esc(shown)]
    used, hit = set(), []
    for gid, title, pick in groups:
        items = [(r, p, s) for r, p, s in files if r not in used and pick(r)]
        if not items:
            continue
        o.append('<h2 id="%s">%s</h2>' % (gid, esc(title)))
        if gid == "cmd":  # 启动命令、环境快照放最前，方便直接看
            items.sort(key=lambda x: (0 if x[0].endswith("COMMANDS.md") else 1 if x[0].endswith("env_snapshot.txt") else 2, x[0]))
        for rel, p, size in items:
            used.add(rel)
            anchor = "env" if rel == "cmd/env_snapshot.txt" else "f-" + re.sub(r"[^A-Za-z0-9]+", "-", rel).strip("-").lower()
            ext = p.suffix.lower()
            preview = ext in ART_TEXT_EXT and size <= ART_MAX_BYTES
            o.append('<details class="art-file" id="%s"><summary><code>%s</code> <span class="muted">%s</span>%s</summary>'
                     % (anchor, esc(rel), human_size(size), "" if preview else ' <span class="muted">· 太大或二进制，未内嵌</span>'))
            if preview:
                raw = read(p)
                masked = mask_secrets(raw)
                if masked != raw:
                    hit.append(rel)
                    o.append('<p class="muted">这个文件里有疑似凭据的内容，网页里已遮蔽。凭据不该留在实验目录里，请删掉源文件里的那段。</p>')
                o.append("<pre>%s</pre>" % esc(masked))
            o.append("</details>")
    if not files:
        o.append('<p class="muted">这个实验目录里还没有产物文件。</p>')
    if hit and warnings is not None:
        warnings.append("%s 里有疑似凭据，网页里已遮蔽：%s。请删掉源文件里的那段。" % (shown, "、".join(hit)))
    return "".join(o)


def round_of(header, name=""):
    """取文档或实验的轮次号，默认 1。优先读头部“轮次”，其次读文件名 rN_ / -rN。"""
    v = header.get("轮次") if header else None
    if v:
        m = re.search(r"\d+", str(v))
        if m:
            return max(1, int(m.group()))
    m = re.match(r"r(\d+)_", name, re.I) or re.search(r"-r(\d+)$", name, re.I)
    return max(1, int(m.group(1))) if m else 1


def is_final_dir(name):
    """最终实验目录：exp-final，第 N 轮 exp-final-rN。"""
    return bool(re.match(r"exp-final(?:-r\d+)?$", name))


def base_version(name):
    """基线目录的版本号：exp-base 是 1；同一轮重测 exp-base-v2、新一轮 exp-base-r2 都是 2；
    第 2 轮里同一轮内再重测 exp-base-r2-v3 是 3。不是基线目录返回 None。"""
    m = re.match(r"exp-base(?:[-_](?:r(\d+))?)?(?:[-_]v(\d+))?$", name)
    if not m or not (m.group(1) or m.group(2)):
        return 1 if re.match(r"exp-base$", name) else None
    return int(m.group(2) or m.group(1))


def verdict_text(e):
    return str(e["header"].get("判定") or "").strip()


def verdict_valid(e):
    """判定以“有效”开头才算有效，后面可以跟说明（如“有效（数据门禁全过）”）。标了作废的不算。"""
    return verdict_text(e).startswith("有效") and not e["voided"]


def verdict_pending(e):
    """判定还没出：空，或以“未验证”“待填”开头。"""
    s = verdict_text(e)
    return (not s) or s.startswith(("未验证", "待填"))


def report_filled(e):
    """报告已填：有报告，而且不是模板，或者判定已经写了“有效”。
    判定有效说明结果已经出来，正文里即使还留着个别占位符，也按已填报，不显示成“上机中、没有结果”。"""
    return bool(e["res"]) and (not e["scaffold"] or verdict_valid(e))


def run_state(e):
    """普通实验执行到哪一步。返回 (标签, 说明)。基线和最终实验另有判定，不走这里。

    本轮关闭、延期这类没做成的，先看卡和报告里写的状态。报告还是模板时，绝不把空模板当结果：明确说没上机、没结果。
    """
    ab = e.get("abort") or {}
    if ab:
        return ab["state"], ab.get("reason") or "原因见实验页"
    if not e["res"]:
        return "未开始", "只有实验卡，还没上机"
    if not report_filled(e):
        if e["minutes"]:
            return "上机中", "已占卡 %s 分钟，报告还没填" % fmt(e["minutes"])
        if str(e["card_header"].get("审核", e["header"].get("审核", ""))).strip().startswith("通过"):
            return "待上机", "实验卡已过审，等卡槽上机"
        return "卡待审", "实验卡还没过审"
    return "已出结果", ""


CLOSED_STATES = ("本轮关闭", "永久关闭", "延期", "中止")


def abort_info(e):
    """没做或中途停下的原因。

    状态写在卡或报告头部的“状态”里，两个都认；报告“判定”里直接写状态也算。
    原因、重开条件、证据写成一行一个字段，报告第 9 节和卡第 6 节都认。值为空的行跳过，不拿下一行顶替。

    返回 {} 或 {state, reason, reopen, evidence}。状态取值：本轮关闭、延期、永久关闭、中止。
    """
    states = [str((e.get("card_header") or {}).get("状态", "")).strip(),
              str(e["header"].get("状态", "")).strip(), verdict_text(e)]
    state = next((s for s in CLOSED_STATES if any(x.startswith(s) for x in states)), "")
    if not state:
        return {}
    texts = [t for t in (e["res"], e["exp"]) if t]

    def first(*labels):
        for t in texts:
            for lab in labels:
                v = labeled_line(t, lab)
                if v:
                    return v
        return ""

    reason = first("未执行原因", "没做原因", "中止原因")
    reopen = first("重开条件")
    evidence = first("证据路径", "证据")
    if not reason:  # 没按字段写，就取“未执行或中止”那一节的第一句正文
        for t in texts:
            sec = strip_comments(section(t, "未执行或中止") or section(t, "中止原因"))
            for l in sec.splitlines():
                s = re.sub(r"^[-*+]\s*", "", l).strip()
                if not s or s.startswith(("#", "|")):
                    continue
                if re.fullmatch(r"[^：:]{1,12}[：:]", s):  # 只有标签、没有值的行
                    continue
                if "<" in s and has_placeholder(s):  # 模板里的占位提示
                    continue
                reason = s
                break
            if reason:
                break
    return {"state": state, "reason": reason, "reopen": reopen, "evidence": evidence}


def exp_by_key(exps, key):
    """按计划表里的编号找实验目录。exp1 只匹配 exp1_…，不会匹配 exp10_…、exp12_…。
    exp-base、exp-final 没有编号，按目录名开头匹配。"""
    m = re.fullmatch(r"exp(\d+)", key)
    if m:
        for x in exps:
            mx = re.match(r"exp(\d+)", x["name"])
            if mx and int(mx.group(1)) == int(m.group(1)):
                return x
        return None
    return next((x for x in exps if x["name"].lower().startswith(key)), None)


def exp_key(d):
    """实验目录的排序键：基线最前，编号实验居中，最终实验最后。"""
    v = base_version(d.name)
    if v is not None:
        return (0, v, d.name)
    mf = re.match(r"exp-final(?:-r(\d+))?$", d.name)
    if mf:
        return (2, int(mf.group(1) or 1), d.name)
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


def canonical_baseline(project):
    """项目卡“本轮对照”写明的基线目录名；口径重采后仍能指对基线。"""
    p = project / "PROJECT.md"
    if not p.exists():
        return ""
    m = re.search(r"本轮对照[)）]?[:：]\s*`?([A-Za-z0-9_\-]+)`?", read(p))
    return m.group(1) if m else ""


def load_exps(project, warnings):
    exps = []
    canonical = canonical_baseline(project)
    root = project / "exps"
    if not root.is_dir():
        return exps
    for d in sorted((p for p in root.iterdir() if p.is_dir()), key=exp_key):
        ep, rp = d / "EXP.md", d / "RESULT.md"
        if not ep.exists() and not rp.exists():
            continue
        e = {"dir": d, "name": d.name, "exp": None, "res": None, "header": {}, "card_header": {}, "aim": "",
             "verdict": "", "opinion": "", "scaffold": False, "is_final": False}
        if ep.exists():
            e["exp"] = read(ep)
            h = parse_header(e["exp"])
            if not h:
                warnings.append("实验卡没有头部注释：" + str(ep))
            e["card_header"] = h
            e["header"].update(h)
        if rp.exists():
            e["res"] = read(rp)
            h = parse_header(e["res"])
            if not h:
                warnings.append("实验报告没有头部注释：" + str(rp))
            for k in ("判定", "机时", "指标", "预期", "偏差归因", "状态", "轮次", "对照"):
                if k in h:
                    e["header"][k] = h[k]
        title = (strip_prefix(h1(e["exp"] or ""), "最终实验卡：", "实验卡：")
                 or strip_prefix(h1(e["res"] or ""), "最终实验报告：", "实验报告："))
        e["title"] = clean_title(title, d.name)
        e["is_final"] = is_final_dir(d.name)
        e["base_version"] = base_version(d.name)
        e["is_baseline"] = e["base_version"] is not None  # 基线目录：exp-base、exp-base-vN、exp-base-rN
        e["voided"] = any("作废" in str(e["header"].get(k, "")) for k in ("判定", "状态"))
        e["round"] = round_of(e["header"], d.name)
        e["aim"] = labeled_line(e["exp"], "要回答的问题")
        if is_scaffold(e["aim"]):  # 模板里的占位提示不算目的
            e["aim"] = ""
        e["verdict"], e["opinion"] = se_verdict(e["res"]) if e["res"] else ("", "")
        # 报告是不是模板只看报告自己：卡的标题没填，不能把已经填好的报告也当成没结果
        res_title = strip_prefix(h1(e["res"] or ""), "最终实验报告：", "实验报告：")
        e["scaffold"] = is_scaffold(e["res"], res_title) if e["res"] else False
        e["abort"] = abort_info(e) if not e["is_baseline"] and not e["is_final"] else {}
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
    # 当前基线只有一个：版本最大、报告判定为“有效”的基线目录。新基线一过门禁，界面就换成它，不依赖谁记得改项目卡。
    # exp-base-r2 和 exp-base-v2 算同一个版本号（rN、vN 共用一个序列），并列时取轮次新的，再取日期新的。
    # 没有任何有效基线时（刚开工，或全被作废），退回项目卡“本轮对照”所指的基线目录，再退回 exp-base。
    # 其余基线目录不算实验：不画柱子、不进实验详情，只在阶段 1 和导航里带“历史基线”或“重测中”字样出现。
    base_cands = [e for e in exps if e["is_baseline"]]
    valid = [e for e in base_cands if verdict_valid(e)]
    active = max(valid, key=lambda e: (e["base_version"], e["round"], str(e["header"].get("日期", "")), e["name"])) if valid else None
    if active is None:
        active = (next((e for e in base_cands if e["name"] == canonical), None)
                  or next((e for e in base_cands if e["name"] == "exp-base"), None)
                  or (base_cands[0] if base_cands else None))
    base_names = {e["name"] for e in base_cands}
    if canonical and not any(e["name"] == canonical for e in exps):
        warnings.append("项目卡“本轮对照”写的是 %s，但 exps/ 下没有这个目录。" % canonical)
    elif canonical in base_names and active is not None and canonical != active["name"]:
        warnings.append("基线已更新：页面按当前基线 %s 显示，项目卡“本轮对照”还写着 %s。请改项目卡，并把目标表的基线列换成新基线的数。"
                        % (active["name"], canonical))
    if active is not None and active["voided"]:
        warnings.append("当前基线 %s 已标作废，而且没有别的有效基线。请让测试重采基线。" % active["name"])
    base_name = active["name"] if active else "exp-base"
    for e in exps:
        e["is_base"] = e is active
        ref = e["header"].get("对照")
        if not ref and not e["is_baseline"]:
            # 报告头部没写“对照”：按同一轮里最早的基线算（没写对照的旧报告都是对它测的），并提醒补上。
            # 不能默认成当前基线，否则基线重测后这些实验会被悄悄换成按新基线比较。
            same = [b for b in base_cands if b["round"] == e["round"]]
            ref = min(same, key=lambda b: b["base_version"])["name"] if same else base_name
            warnings.append("%s 的报告头部没写“对照”，相对基线先按 %s 算。请在头部补上“对照: <实际对照的目录名>”。" % (e["name"], ref))
        e["baseline"] = ref or "基线不适用"
    old_names = []
    for e in base_cands:
        if e is active:
            continue
        old_names.append(e["name"])
        if verdict_valid(e) and active is not None:
            warnings.append("基线已换成 %s：旧基线 %s 的 RESULT.md 头部请把“判定”改成“作废”，写明被谁替代、原因。"
                            % (active["name"], e["name"]))
    stale = [e["name"] for e in exps
             if not e["is_baseline"] and not e["is_final"] and not e["voided"]
             and any(e["baseline"].startswith(n) for n in old_names)
             and not row_value(e["res"], "对照说明")]  # 报告里写了“对照说明”的，说明已经处理过
    if stale:
        warnings.append("这些实验对照的是旧基线（%s）：%s。口径没变就保留，并在报告里注明；口径变了要作废或重测。"
                        % ("、".join(old_names), "、".join(stale)))
    # 当前基线排最前，历史基线按版本从新到旧，其余按实验号
    exps.sort(key=lambda e: (0 if e["is_base"] else 1 if e["is_baseline"] else 2,
                             -e["base_version"] if e["is_baseline"] else 0, exp_key(e["dir"])))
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
        return any(e["is_base"] for e in exps) if base else any(not e["is_baseline"] and not e["is_final"] for e in exps)

    analysis_types = {"模型结构报告", "分析报告", "SE点评与实验计划"}
    bl = [e for e in exps if e["is_baseline"]]
    cur = next((e for e in bl if e["is_base"]), None)
    redo = [e for e in bl if not e["is_base"] and not e["voided"] and verdict_pending(e)]
    derived = {
        0: state("需求确认单"),
        1: ("完成" if cur is not None and report_filled(cur) and not verdict_pending(cur) and not redo
            else "进行中" if bl else "未开始"),
        2: state("SE点评与实验计划") if state("SE点评与实验计划") != "未开始"
             else "进行中" if any(d["type"] in analysis_types for d in docs) else "未开始",
        3: ("完成" if state("调优方案") == "完成" else "进行中" if has_exp(False) else "未开始"),
        4: ("完成" if state("验收报告") == "完成" and state("调优方案") == "完成"
            else "进行中" if (state("调优方案") != "未开始" or state("验收报告") != "未开始"
                              or any(e["is_final"] for e in exps)) else "未开始"),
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
            if re.search(r"exp-?final", no, re.I):
                key = "exp-final"
            else:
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
            e = exp_by_key(exps, key)
            sub = ""
            ab = e.get("abort") if e else None
            if ab:  # 没做成的实验先按关闭态显示，报告填得再完整也不算“进行中”
                sub = ab["state"]
                verdict = "未验证"
                state = "本轮关闭"
            elif e and report_filled(e):
                verdict = e["header"].get("判定") or "未验证"
                state = "进行中" if verdict_pending(e) else "完成"  # 判定出了就算做完，后面带说明的也算
            elif e:
                label, _ = run_state(e)
                sub = label
                verdict = "未出结果"
                state = "进行中" if label in ("卡待审", "待上机", "上机中") else "未开始"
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
                         "kind": col(r, "改动代价", "代价", "只改参数", "改动", "实验卡"),
                         "exp": e, "state": state, "verdict": verdict, "sub": sub,
                         "used": e["minutes"] if e else None})
    rows.sort(key=lambda p: (2 if p["key"] == "exp-final" else 0 if p["key"].startswith("exp-base") else 1,
                             prio_rank(p["prio"]),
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
main{padding:26px 36px;min-width:0}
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
.art-file{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:var(--panel)}
.art-file summary{cursor:pointer;padding:8px 12px;font-size:13px}
.art-file pre{margin:0;padding:12px;border-top:1px solid var(--line);font-size:12px;line-height:1.5;overflow:auto;max-height:520px;white-space:pre-wrap;word-break:break-all}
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
.two{display:grid;grid-template-columns:1fr 1fr;gap:24px;align-items:start}
.two>section{min-width:0}
.nav-toggle{display:block;width:100%;text-align:left;background:none;border:0;color:var(--dim);font:13px/1.6 inherit;cursor:pointer;padding:3px 8px;margin:0 0 8px;border-radius:6px;white-space:nowrap;overflow:hidden}
.nav-toggle:hover{background:var(--line2);color:var(--txt)}
.nav-toggle::before{content:"« 收起导航"}
body.nav-hidden .layout{grid-template-columns:30px 1fr}
body.nav-hidden nav{padding:8px 2px;overflow:hidden}
body.nav-hidden nav>*:not(.nav-toggle){display:none}
body.nav-hidden .nav-toggle{padding:3px 0;text-align:center}
body.nav-hidden .nav-toggle::before{content:"»"}
@media (max-width:1000px){.layout{grid-template-columns:1fr}nav{position:static;max-height:none}
body.nav-hidden .layout{grid-template-columns:1fr}body.nav-hidden nav{padding:18px 14px}
body.nav-hidden nav>*:not(.nav-toggle){display:block}.nav-toggle{display:none}
.two{grid-template-columns:1fr}.pipe,.stagebar{grid-template-columns:repeat(3,1fr)}.exp-kv{grid-template-columns:1fr}main{padding:18px}}
"""


def page(title, nav, body, css=CSS, extra_css="", wide=False):
    """wide 参数已不再需要（所有页面都不限宽），保留只为兼容调用方。"""
    mcls = ' class="wide"' if wide else ""
    toggle = ('<button type="button" class="nav-toggle" aria-label="收起或展开左侧导航" '
              'onclick="document.body.classList.toggle(\'nav-hidden\');'
              'try{localStorage.setItem(\'six-nav\',document.body.classList.contains(\'nav-hidden\')?\'1\':\'0\')}catch(e){}"></button>')
    restore = '<script>try{if(localStorage.getItem("six-nav")==="1")document.body.classList.add("nav-hidden")}catch(e){}</script>'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><style>%s\n%s</style></head><body>%s'
            '<div class="layout"><nav>%s%s</nav><main%s>%s</main></div></body></html>'
            % (esc(title), css, extra_css, restore, toggle, nav, mcls, body))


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
        # 没有文档指向时，在基线目录里找 prof：和当前基线同一条规则，版本最大的有效基线优先，已作废的不取
        bases = [p for p in project.glob("exps/exp-base*") if p.is_dir() and base_version(p.name) is not None]
        bases.sort(key=lambda p: -(base_version(p.name) or 1))
        for b in bases:
            rp = b / "RESULT.md"
            if not rp.exists():
                continue
            h = parse_header(read(rp))
            if "作废" in (str(h.get("判定", "")) + str(h.get("状态", ""))) or str(h.get("判定", "")).startswith("无效"):
                continue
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
    first_base = next((e for e in exps if e["is_base"]), None)
    if statuses.get(1) != "暂停" and any(
            e["is_baseline"] and not e["is_base"] and not e["voided"] and verdict_pending(e)
            and e["base_version"] > (first_base["base_version"] if first_base else 0) for e in exps):
        statuses[1] = "进行中"  # 基线重测期间按进行中显示，项目卡里还写着“完成”也一样
    plan_doc, plan_rows = load_plan(docs, exps)
    # 最终实验固定一行：没有就显示未开始，有目录后跟着真实进度走
    finals = [e for e in exps if e["is_final"]]
    final = finals[-1] if finals else None
    acc_docs = [d for d in docs if d["type"] == "验收报告" and not d.get("voided")]
    acc = acc_docs[0] if acc_docs else None  # docs 按轮次从新到旧排，取最新一轮
    acc_verdict = str(acc["header"].get("判定") or "").strip() if acc else ""
    acc_done = bool(acc) and acc["header"].get("状态") == "完成" and acc_verdict in ("通过", "不通过")
    acc_ok = acc_done and acc_verdict == "通过"

    def final_progress():
        if not final:
            return "未开始", "未开始"
        measured = report_filled(final) and (
            verdict_valid(final) or verdict_text(final).startswith("通过"))
        if measured and acc_done:
            return "完成", "验收" + acc_verdict
        if measured:
            return "进行中", "待验收签字"
        return "进行中", (final["header"].get("判定") or "未出结果") if final["res"] else "已建目录，报告未填"

    fstate, fverdict = final_progress()
    frow = next((p for p in plan_rows if p["key"] == "exp-final"), None)
    if frow is None:
        plan_rows.append({"no": "exp-final", "key": "exp-final", "fo": "测试", "change": "", "gain": "",
                          "est": None, "est_raw": "", "prio": "—", "deps": "", "kind": "", "exp": final,
                          "aim": "最终方案：采纳的改动合在一起，由测试独立验收", "state": fstate, "verdict": fverdict,
                          "used": final["minutes"] if final else None})
    else:
        frow.update(exp=final, state=fstate, verdict=fverdict, used=final["minutes"] if final else None)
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
    close_reason = ""  # 阶段为什么收口：机时用完、用户叫停、验收不达标等，写在项目卡里
    mc = re.search(r"^收口原因[:：]\s*(.*)$", proj_text, re.M)
    if mc:
        cv = mc.group(1).strip()
        if cv and not cv.startswith(("无", "<", "—", "-")):
            close_reason = cv
    cur_round = 1
    mr = re.search(r"^当前轮次[:：]\s*(\d+)", proj_text, re.M)
    if mr:
        cur_round = max(1, int(mr.group(1)))

    base = next((e for e in exps if e["is_base"]), None)  # 当前基线，最多一个
    bases = [e for e in exps if e["is_baseline"]]  # 当前基线在前，历史基线按版本从新到旧
    old_bases = [e for e in bases if not e["is_base"]]
    base_name = base["name"] if base else "exp-base"
    exp_by_name = {e["name"]: e for e in exps}

    def base_role(b):
        """非当前基线的称呼：比当前基线新、判定还没出的（未验证），是“重测中”；判定出了但没被采用的，是“历史基线”。"""
        if b["is_base"]:
            return "当前基线"
        newer = b["base_version"] > (base["base_version"] if base else 0)
        if newer and not b["voided"] and verdict_pending(b):
            return "重测中"
        return "历史基线"

    def base_note(b):
        """历史基线的括注：比当前基线旧的是被替代，比当前基线新却没被采用的是未采用。"""
        if b["is_base"]:
            return ""
        if b["base_version"] > (base["base_version"] if base else 0):
            return "（未采用）"
        return ("（已被 %s 替代）" % base["name"]) if base else ""

    def find_exp(ref):
        """按“对照”找实验：先按目录名精确匹配；对照文字以目录名开头的也算（如“exp1_20261203_mtp k=3”）。"""
        if not ref:
            return None
        e = exp_by_name.get(ref)
        return e if e is not None else next((x for x in exps if ref.startswith(x["name"])), None)

    base_metrics = base["metrics"] if base else {}
    tuning_exps = [e for e in exps if not e["is_baseline"] and not e["is_final"]]  # 阶段 3 的独立实验，不含基线和最终实验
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
            return [(("%s%s（%s）" % (rprefix(b["round"]), "基线" if b["is_base"] else base_role(b), b["name"])),
                     b["page"], b["title"]) for b in bases]
        if k == 3:
            return [(("%s%s" % (rprefix(e["round"]), e["name"])), e["page"], e["title"]) for e in tuning_exps]
        if k == 4:
            return [(("%s最终实验 exp-final" % rprefix(e["round"])), e["page"], e["title"]) for e in finals] + \
                   [(("%s%s" % (rprefix(d["round"]), d["title"])), d["page"], d["title"]) for d in stage_docs(k)]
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
        is_final = e["is_final"]
        is_baseline = e["is_baseline"]
        est = num(h.get("预计机时"))
        est_s = "（预计 %s）" % fmt(est) if est is not None else ""
        r_meta = ("%s" % rtag(e["round"])) if multi_round else ""
        base_meta = (" · 对照 <code>%s</code>" % esc(e["baseline"])) if (not is_base and e["baseline"] != base_name) else ""
        # 产物按钮：直接跳实验目录里的命令、环境快照、prof、原始数据
        art_page = e["page"][:-5] + "_art.html"
        art_rel = rel(art_page, e["page"])
        prof_page = ""
        prof_hits = sorted(e["dir"].glob("prof/**/report.html"))
        if prof_hits:
            prof_page = "prof/%s.html" % e["page"].replace("/", "_")[:-5]
            (out / prof_page).write_text(read(prof_hits[0]), encoding="utf-8")
        def has_files(*names):
            return any(p.is_file() and p.name not in (".gitkeep", ".DS_Store")
                       for n in names for p in (e["dir"] / n).rglob("*"))
        btns = ['<a class="md-tab" href="%s">产物目录</a>' % art_rel]
        if has_files("cmd"):
            btns.append('<a class="md-tab" href="%s#cmd">启动命令</a>' % art_rel)
        if (e["dir"] / "cmd" / "env_snapshot.txt").exists():
            btns.append('<a class="md-tab" href="%s#env">环境快照</a>' % art_rel)
        if has_files("prof", "hostprof"):
            btns.append('<a class="md-tab" href="%s#prof">Prof 文件</a>' % art_rel)
        if has_files("aiperf", "result"):
            btns.append('<a class="md-tab" href="%s#data">原始数据</a>' % art_rel)
        if prof_page:
            btns.append('<a class="md-tab" href="%s">打开 Prof 树表 →</a>' % rel(prof_page, e["page"]))
        btns_html = '<div class="md-tabs">%s</div>' % "".join(btns)
        if is_baseline:
            # 基线一般没有实验卡。没有就不出“实验卡”那一栏，也不出 FO、SE 审核这些实验才有的字段；有的话接在报告后面。
            role = base_role(e) + base_note(e)
            head = ("<h1>%s</h1><div class='meta'>%s%s · 作者：%s · 状态 %s · 报告判定 %s · 机时 %s 分钟</div>") % (
                esc(e["title"]), r_meta, esc(role), esc(h.get("作者", "测试")), badge(h.get("状态")),
                badge(h.get("判定")), fmt(e["minutes"]))
            body = head + btns_html + (md_pane("基线实验报告" if is_base else base_role(e) + "报告",
                                               e["dir"] / "RESULT.md", e["res"], e["page"])
                                       if e["res"] else "<p class='muted'>没有实验报告。</p>")
            if e["exp"]:
                body += md_pane("实验卡", e["dir"] / "EXP.md", e["exp"], e["page"])
        else:
            ab = (e.get("abort") or {}) if (not is_final and not is_baseline) else {}
            unfilled = e["res"] is not None and not report_filled(e)  # 有报告但还是模板
            if is_final:
                acc_txt = (" · 验收 %s" % badge(acc_verdict)) if acc_verdict else ""
                acc_link = (" <a href='%s'>验收报告 →</a>" % rel(acc["page"], e["page"])) if acc else ""
                head = ("<h1>%s</h1><div class='meta'>%s最终实验 · 卡：SE · 执行：测试%s · 状态 %s · 报告判定 %s · "
                        "机时 %s 分钟%s</div>%s") % (
                    esc(e["title"]), r_meta, base_meta, badge(h.get("状态")),
                    badge("待填" if unfilled else h.get("判定")), fmt(e["minutes"]), acc_txt, acc_link)
            else:
                label, detail = run_state(e)
                if label == "已出结果":
                    head = ("<h1>%s</h1><div class='meta'>%sFO：%s%s · 状态 %s · SE 审核 %s · 报告判定 %s · 偏差归因 %s · "
                            "机时 %s 分钟%s</div>") % (
                        esc(e["title"]), r_meta, esc(h.get("FO", "—")), base_meta, badge(h.get("状态")), badge(h.get("审核")),
                        badge("待填" if unfilled else h.get("判定")), badge(h.get("偏差归因")), fmt(e["minutes"]), est_s)
                else:
                    head = ("<h1>%s</h1><div class='meta'>%sFO：%s%s · %s · SE 审核 %s · 机时 %s 分钟%s</div>") % (
                        esc(e["title"]), r_meta, esc(h.get("FO", "—")), base_meta, badge(label),
                        badge(h.get("审核")), fmt(e["minutes"]), est_s)
            if ab:
                # 没做成的实验只说没做成的原因，不再提示“上机测完后填 RESULT.md”
                lines = [("原因：%s" % ab["reason"]) if ab["reason"] else "原因：报告和卡里都没写，补上。"]
                if ab.get("reopen"):
                    lines.append("重开条件：%s" % ab["reopen"])
                if ab.get("evidence"):
                    lines.append("证据：%s" % ab["evidence"])
                head += ("<div class='stage-todo' style='margin:0 0 16px'><strong>%s，没有结果</strong>"
                         "<p class='muted'>%s</p></div>") % (esc(ab["state"]), "<br>".join(esc(x) for x in lines))
            elif unfilled:
                if is_final:
                    detail = "SE 的最终方案卡已出，等卡槽由测试执行"
                else:
                    _, detail = run_state(e)
                est_min = num(h.get("预计机时"))
                head += ("<div class='stage-todo' style='margin:0 0 16px'><strong>实验还没执行，没有结果</strong>"
                         "<p class='muted'>%s。已用机时 %s 分钟%s。上机测完后把结果填进 RESULT.md。</p></div>") % (
                    esc(detail.rstrip("。")), fmt(e["minutes"]),
                    ("，预计 %s 分钟" % fmt(est_min)) if est_min is not None else "")
            left = md_pane("最终实验卡" if is_final else "实验卡", e["dir"] / "EXP.md", e["exp"], e["page"]) if e["exp"] else "<div class='md-pane muted'>没有 EXP.md</div>"
            if unfilled:
                # 报告还是模板时不整篇铺出来，免得空表被当成结论
                why = "实验没做成，原因见页头。" if ab else "上机测完后按模板填写。"
                right = ('<section class="md-pane"><div class="md-pane-head"><span class="title">实验报告</span>'
                         '<div style="display:flex;align-items:center;gap:10px"><span class="src">%s</span></div></div>'
                         '<p class="muted">报告还是模板，没有结果。%s</p></section>'
                         % (esc((e["dir"] / "RESULT.md").resolve().relative_to(project).as_posix()), why))
            else:
                right = md_pane("最终实验报告" if is_final else "实验报告", e["dir"] / "RESULT.md", e["res"], e["page"]) if e["res"] else "<div class='md-pane muted'>没有 RESULT.md</div>"
            body = head + btns_html + '<div class="two">' + left + right + "</div>"
        for ep_extra, txt_extra in e["extras"]:
            body += md_pane(h1(txt_extra) or ep_extra.stem, ep_extra, txt_extra, e["page"])
        (out / e["page"]).write_text(page(e["title"], nav(e["page"]), body), encoding="utf-8")
        art_title = e["title"] + " · 产物"
        (out / art_page).write_text(
            page(art_title, nav(art_page),
                 "<h1>%s</h1><p class='muted'>实验目录里的脚本、环境快照、prof 与原始数据。</p>%s"
                 % (esc(art_title), artifact_html(e["dir"], project, warnings))),
            encoding="utf-8")

    # ---- 共用渲染块：阶段条、柱状图、展开实验卡片 ----
    def stage_hint(k):
        if k == 1:
            redo = [b for b in old_bases if base_role(b) == "重测中"]
            if redo:  # 有比当前基线更新的基线目录，还没出有效判定
                return "基线重测中（%s）" % "、".join(b["name"] for b in redo)
            return ("基线 %s 已采" % base["name"]) if base else "待采基线"
        if k == 3:
            if plan_rows:
                done = sum(1 for p in plan_rows if p["state"] == "完成")
                doing = sum(1 for p in plan_rows if p["state"] == "进行中")
                closed = sum(1 for p in plan_rows if p["state"] == "本轮关闭")
                subs = {}
                for p in plan_rows:
                    if p.get("sub") and p["state"] == "进行中":
                        subs[p["sub"]] = subs.get(p["sub"], 0) + 1
                extra = ("（%s）" % "，".join("%s %d" % (s, n) for s, n in subs.items())) if subs else ""
                closed_txt = (" · 本轮关闭 %d" % closed) if closed else ""
                return "计划 %d · 完成 %d · 进行中 %d%s%s" % (len(plan_rows), done, doing, extra, closed_txt)
            return ("%d 个独立实验" % len(tuning_exps)) if tuning_exps else "待做实验"
        if k == 4 and final:
            return ("最终实验验收" + acc_verdict) if acc_done else "最终实验进行中"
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
        closed = sum(1 for p in plan_rows if p["state"] == "本轮关闭")
        todo = len(plan_rows) - done - doing - closed
        est_sum = sum(p["est"] or 0 for p in plan_rows)
        used_sum = sum(p["used"] or 0 for p in plan_rows)
        src = ""
        if plan_doc:
            pg = pages.get(plan_doc["src"].resolve())
            src = ("来源：<a href='%s'>%s</a>。" % (rel(pg, active), esc(plan_doc["title"]))) if pg else ""
        base_link = ""
        if base:
            base_link = "基线：<a href='%s'>%s</a>。" % (rel(base["page"], active), esc(base["name"]))
        if old_bases:  # 被重测替代或正在重测的基线只留入口，不再当实验展示
            for word in ("重测中", "历史基线"):
                grp = [b for b in old_bases if base_role(b) == word]
                if grp:
                    base_link += word + "：" + "、".join(
                        "<a href='%s'>%s</a>" % (rel(b["page"], active), esc(b["name"])) for b in grp) + "。"
        head = ("<p class='muted'>共 %d 项：完成 %d，进行中 %d%s，未开始 %d。计划占卡机时 %s 分钟，已用 %s 分钟。%s%s</p>"
                % (len(plan_rows), done, doing, ("，本轮关闭 %d" % closed) if closed else "", todo,
                   fmt(est_sum), fmt(used_sum), base_link, src))
        t = ["<div class='tbl'><table><thead><tr><th>优先级</th><th>编号</th><th>目标</th>"
             "<th>预期收益 / 代价</th><th>FO</th><th>状态</th><th>结果</th>"
             "<th>机时（计划 / 已用）</th></tr></thead><tbody>"]
        for p in plan_rows:
            e = p["exp"]
            no = ("<a href='%s'>%s</a>" % (rel(e["page"], active), esc(p["no"]))) if e else esc(p["no"])
            aim = p["aim"] or (e["title"] if e else "")
            gc = " · ".join(x for x in (p["gain"], p["kind"]) if x) or "—"
            est_txt = p["est_raw"] or "—"
            if est_txt != "—" and not re.search(r"(分钟|min)", est_txt):
                est_txt += " 分钟"
            used_txt = ("%s 分钟" % fmt(p["used"])) if p["used"] is not None else "—"
            if p["key"] == "exp-final":  # 最终实验看的是验收结论
                if not e:
                    res = "<span class='muted'>—</span>"
                elif not report_filled(e):
                    res = "<span class='muted'>已建目录，报告未填</span>"
                elif acc_done:
                    res = badge(acc_verdict)
                else:
                    res = badge(e["header"].get("判定")) + " <span class='muted'>待验收签字</span>"
            elif e and e.get("abort"):  # 没做成的先按关闭态显示，不看报告填没填
                res = badge("未验证") + " <span class='muted'>%s，原因见实验页</span>" % esc(e["abort"]["state"])
            elif e and report_filled(e):
                res = badge(e["header"].get("判定"))
                if e["verdict"]:
                    res += " " + esc(e["verdict"])
            elif e:
                label, _ = run_state(e)
                res = "<span class='muted'>无结果（%s）</span>" % esc(label)
            else:
                res = "<span class='muted'>—</span>"
            state_cell = badge(p["sub"]) if p.get("sub") else badge(p["state"])
            t.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                     % (prio_badge(p["prio"]), no, esc(aim), esc(gc), esc(p["fo"]), state_cell, res,
                        "%s / %s" % (esc(est_txt), used_txt)))
        t.append("</tbody></table></div>")
        planned = {id(p["exp"]) for p in plan_rows if p["exp"]}
        loose = [e for e in exps if not e["is_baseline"] and not e["is_final"] and not e.get("voided")
                 and id(e) not in planned]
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
             "<span><i class='sw' style='background:var(--acc)'></i>独立实验</span>"]
        if finals:
            c.append("<span><i class='sw' style='background:var(--good)'></i>最终方案</span>")
        c.append("<span><i class='sw-line'></i>目标值</span></div><div class='charts'>")
        for x in chart_specs:
            pts = []
            for e in exps:
                if e.get("voided") or (e["is_baseline"] and not e["is_base"]):  # 历史基线和作废的不画
                    continue
                if e["is_base"]:
                    lab = ("基线-R%d" % e["round"]) if (multi_round and e["round"] > 1) else "基线"
                elif e["is_final"]:
                    lab = ("最终方案-R%d" % e["round"]) if (multi_round and e["round"] > 1) else "最终方案"
                else:
                    short = re.sub(r"_\d{8}.*$", "", e["name"])
                    lab = ("R%d·%s" % (e["round"], short)) if multi_round else short
                pts.append((lab, e["metrics"].get(x["key"]), e["is_base"], e["is_final"]))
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
            elif is_final:
                meta = ["<span>卡：SE · 执行：测试</span>", "<span>报告判定 %s</span>" % badge(h.get("判定"))]
                if acc_verdict:
                    meta.append("<span>验收 %s</span>" % badge(acc_verdict))
            else:
                meta = []
                if e["baseline"] != base_name:
                    ref_now = find_exp(e["baseline"])
                    tag = "历史基线" if (ref_now is not None and ref_now["is_baseline"]) else "对照"
                    meta.append("<span>%s <code>%s</code></span>" % (tag, esc(e["baseline"])))
                meta.append("<span>实验卡审核 %s</span>" % badge(h.get("审核")))
                label, detail = run_state(e)
                if label == "已出结果":
                    meta.append("<span>偏差归因 %s</span>" % badge(h.get("偏差归因")))
                else:
                    meta.append("<span>%s</span>" % badge(label))  # 待上机 / 卡待审 / 上机中 / 未开始
            if e["repro"] and report_filled(e):  # 空模板的 0/8 不算复现状态
                done, total = e["repro"]
                meta.append("<span>复现 <span class='badge %s'>%d/%d</span></span>"
                            % ("b-ok" if done == total else "b-warn", done, total))
            kv_items = []
            if not is_base and e["aim"]:
                kv_items.append("<dt>目的</dt><dd>%s</dd>" % esc(e["aim"]))
            if not is_base and not is_final:
                label, _ = run_state(e)
                ab = e.get("abort") or {}
                if label in CLOSED_STATES:
                    kv_items.append("<dt>结果</dt><dd>%s <span class='muted'>（%s）</span></dd>"
                                    % (badge("未验证"), esc(label)))
                    if ab.get("reason"):
                        kv_items.append("<dt>为什么没做</dt><dd>%s</dd>" % esc(ab["reason"]))
                    if ab.get("reopen"):
                        kv_items.append("<dt>重开条件</dt><dd>%s</dd>" % esc(ab["reopen"]))
                elif label != "已出结果":
                    kv_items.append("<dt>结果</dt><dd><span class='muted'>无（%s）</span></dd>" % esc(label))
            if not is_base and e["verdict"]:
                kv_items.append("<dt>SE 结论</dt><dd>%s</dd>" % esc(e["verdict"] + ("。" + e["opinion"] if e["opinion"] else "")))
            if is_final and acc:
                kv_items.append("<dt>验收结论</dt><dd>%s <a href='%s'>验收报告 →</a></dd>"
                                % (badge(acc_verdict) if acc_verdict else "未填", rel(acc["page"], active)))
            kv_html = "<dl class='exp-kv'>%s</dl>" % "".join(kv_items) if kv_items else ""
            m_html = ""
            if e["metrics"]:
                if is_base:
                    mrows = ["<tr><td>%s</td><td>%s</td></tr>" % (esc(key_name.get(k, k)), fmt(v))
                             for k, v in e["metrics"].items()]
                    m_html = ("<div class='tbl'><table><thead><tr><th>指标</th><th>基线实测</th></tr></thead>"
                              "<tbody>" + "".join(mrows) + "</tbody></table></div>")
                elif is_final:  # 最终实验：对基线、对目标
                    tgt = {x["key"]: x["target"] for x in metrics if x["key"]}
                    keys = [x["key"] for x in metrics if x["key"] and x["key"] in e["metrics"]]  # 只列最终实验测了的指标
                    keys += [k for k in e["metrics"] if k not in keys]
                    mrows = []
                    for k in keys:
                        bv, tv, ex, v = base_metrics.get(k), tgt.get(k), e["expect"].get(k), e["metrics"].get(k)
                        rel_b = ("%+.1f pp" % (v - bv)) if (k.endswith("_pct") and v is not None and bv is not None) else sf(pct(v, bv))
                        mrows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td class='hl'>%s</td><td class='hl'>%s</td></tr>" % (
                            esc(key_name.get(k, k)), fmt(bv), fmt(tv), fmt(ex), fmt(v), rel_b))
                    m_html = ("<div class='tbl'><table class='cmp'><thead><tr><th>指标</th><th>基线</th><th>目标</th>"
                              "<th>预期组合</th><th class='hl'>实测</th><th class='hl'>相对基线</th></tr></thead>"
                              "<tbody>" + "".join(mrows) + "</tbody></table></div>")
                else:
                    ref_exp = find_exp(e["baseline"]) or base
                    ref_metrics = ref_exp["metrics"] if ref_exp else base_metrics
                    if not ref_exp or ref_exp["is_base"]:
                        ref_label = "基线"
                    elif ref_exp["is_baseline"]:
                        ref_label = "旧基线 " + ref_exp["name"]
                    else:
                        ref_label = "对照(" + re.sub(r"_\d{8}.*$", "", ref_exp["name"]) + ")"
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
                for b_exp in bases:  # 当前基线在前，历史基线在后
                    if not b_exp["res"]:
                        continue
                    lab = base_role(b_exp) + base_note(b_exp).replace("（", "，").replace("）", "")
                    meta = "%s%s <span class='muted' style='font-size:12px'>%s · 机时 %s 分钟</span>" % (
                        rtag(b_exp["round"]), badge(b_exp["header"].get("判定")), esc(lab), fmt(b_exp["minutes"]))
                    pane = "基线实验报告" if b_exp["is_base"] else base_role(b_exp) + "报告"
                    if b_exp["is_base"] or len(bases) > 1:
                        pane += "（%s）" % b_exp["name"]
                    sb.append(md_pane(pane, b_exp["dir"] / "RESULT.md", b_exp["res"], sp,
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
            sb.append("<h2>实验详情（%d 个）</h2>" % len([e for e in tuning_exps if not e.get("voided")]) + render_exp_cards([e for e in tuning_exps if not e.get("voided")], sp))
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
            if k == 4 and final:
                sb.append("<h2>最终实验</h2>" + render_exp_cards([final], sp))
                sb.append("<h2>指标对比：基线、各实验、最终方案</h2>" + render_charts())
            ds = stage_docs(k)
            if ds:
                sb.append(render_stage_doc_blocks(ds, sp))
            elif k == 4 and final:
                sb.append("<p class='muted'>调优方案和验收报告还没出。</p>")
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
    if close_reason:
        b.append("<div class='stage-head' style='margin-top:12px;border-left-color:var(--warn)'><strong>本轮收口原因</strong> &nbsp; %s</div>" % esc(close_reason))

    b.append("<h2>目标与指标</h2>")
    if metrics:
        b.append("<table><thead><tr><th>指标</th><th>键</th><th>基线</th><th>目标</th><th>当前</th><th>达成</th></tr></thead><tbody>")
        stale_base = []
        for x in metrics:
            ach = badge("达成" if x["achieved"] else "未达成") if x["target_raw"] else '<span class="muted">—</span>'
            cur, cur_src = x["cur"], ""  # 验收通过后，“当前”以最终实验的实测为准
            if acc_ok and final and final["metrics"].get(x["key"]) is not None:
                cur, cur_src = final["metrics"][x["key"]], " <span class='badge b-ok'>验收实测</span>"
            bv, bsrc = x["base"], ""  # 基线值以当前基线报告的头部为准，不依赖项目卡手填
            live = base_metrics.get(x["key"]) if (x["key"] and base) else None
            if live is not None:
                bv = live
                if x["base"] is not None and abs(x["base"] - live) > max(1e-9, abs(live) * 1e-4):
                    bsrc = " <span class='badge b-info'>按 %s 更新</span>" % esc(base["name"])
                    stale_base.append("%s %s→%s" % (x["name"], fmt(x["base"]), fmt(live)))
            b.append("<tr><td>%s</td><td>%s</td><td>%s%s</td><td>%s</td><td>%s%s</td><td>%s</td></tr>" % (
                esc(x["name"]), esc(x["key"]), fmt(bv), bsrc, esc(x["target_raw"]) or "—", fmt(cur), cur_src, ach))
        if stale_base:
            warnings.append("项目卡目标表的基线列还是旧值（%s）。当前基线是 %s，页面已按它的报告显示，请更新项目卡。"
                            % ("、".join(stale_base), base["name"]))
        b.append("</tbody></table>")
    else:
        b.append("<p class='muted'>项目卡的“目标与指标”表还没填。</p>")

    b.append("<h2>实验计划与进度</h2>" + render_plan("index.html"))
    shown = [e for e in exps if not e.get("voided") and (not e["is_baseline"] or e["is_base"])]  # 历史基线不进实验详情
    b.append("<h2>实验详情（%d 个）</h2>" % len(shown) + render_exp_cards(shown, "index.html"))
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
