#!/usr/bin/env python3
"""Render the Ascend prof breakdown as one self-contained HTML file (Excel-like
expandable tree table + block composition bars + task execution timeline).

Hierarchy: Step -> Layer class -> Block (norm/comm/attention/MoE/...) ->
Stage -> Operator task.

Also marks CSS and body with PROF_CSS_START/END and PROF_BODY_START/END so
SixAgents's web.py can embed the exact interactive report directly inside
the model-analysis and stage-2 pages without CSS collisions.

Usage:
  python -I make_html.py <kernel_details.csv> [-o report.html]
      [--profile <name>] [--title "..."] [--subtitle "..."]
      [--gap-us 1500] [--map field=col]
"""
import html
import importlib.util
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROFILE_DIR = HERE / "profiles"


def load_profile(name):
    spec = importlib.util.spec_from_file_location("prof_profile", PROFILE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _opt(flag, default=None):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv and sys.argv.index(flag) + 1 < len(sys.argv) else default


_pname = _opt("--profile", "qwen3_5_moe_48l")
P = load_profile(_pname)
GDN_ANCHOR, FA_ANCHOR = P.GDN_ANCHOR, P.FA_ANCHOR
LAYERS, PICK = P.LAYERS, P.PICK
G_LAYERS = getattr(P, "G_LAYERS", 0)
F_LAYERS = getattr(P, "F_LAYERS", LAYERS - G_LAYERS)
GROUPS, TITLES, TREE = P.GROUPS, P.TITLES, P.TREE


def load_module(name, fn):
    spec = importlib.util.spec_from_file_location(name, HERE / fn)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lo = load_module("lo", "layer_order.py")


def build(path, gap=1500.0):
    rows = lo.load(path)
    seqs, steps, busy = {}, {"prefill": [], "decode": []}, {"prefill": [], "decode": []}
    _chunks = lo.split_chunks(rows, gap)
    for ci, chunk in enumerate(_chunks):
        cls = lo.classify(chunk, ci, len(_chunks))
        if cls == "other":
            continue
        starts = lo.starts_of(chunk)
        n_steps = len(starts) // LAYERS
        if n_steps == 0:
            continue
        ends = starts[: n_steps * LAYERS]  # last full step ends at chunk end
        for s in range(n_steps):
            a = ends[s * LAYERS]
            b = ends[(s + 1) * LAYERS] if (s + 1) * LAYERS < len(ends) else chunk[-1][0] + chunk[-1][1]
            sub = [x for x in chunk if a <= x[0] < b]
            if sub:
                steps[cls].append((sub[-1][0] + sub[-1][1]) - a)
                busy[cls].append(sum(x[1] for x in sub))
        for lc, idx in PICK.items():
            if (cls, lc) in seqs or idx + 1 >= len(starts):
                continue
            a, b = starts[idx], starts[idx + 1]
            seq = [x for x in chunk if a <= x[0] < b]
            if seq and (("linear" if any(x[2] == GDN_ANCHOR for x in seq) else "full") == lc):
                seqs[(cls, lc)] = seq
    return seqs, steps, busy


def row_meta(key, seq):
    """map row index -> (stage_label, group); validate full single coverage."""
    meta = [None] * len(seq)
    for _name, _grp, stages in TREE[key]:
        for label, grp, ranges in stages:
            for a, b in ranges:
                for i in range(a, min(b, len(meta) - 1) + 1):
                    assert meta[i] is None, f"{key} row {i} covered twice"
                    meta[i] = (label, grp)
    missing = [i for i, m in enumerate(meta) if m is None]
    assert not missing, f"{key} uncovered rows {missing}"
    return meta


def esc(s):
    return html.escape(str(s))


PROF_CSS = """
.prof-root{color:var(--txt,#d8dee9)}
.prof-root h1{font-size:22px;margin:6px 0 4px}
.prof-root h2{font-size:16.5px;margin:28px 0 10px;border-bottom:1px solid var(--line,#26313f);padding-bottom:6px}
.prof-root .sub{color:var(--dim,#8b98a5);font-size:12.5px;line-height:1.75}
.prof-root .mono{font-family:Consolas,"Cascadia Mono",ui-monospace,monospace;font-size:11.5px}
.prof-root .p-cards{display:flex;gap:12px;flex-wrap:wrap;margin:14px 0}
.prof-root .p-card{background:var(--panel,#151d26);border:1px solid var(--line,#26313f);border-radius:10px;padding:12px 16px;min-width:160px}
.prof-root .p-card .k{font-size:11.5px;color:var(--dim,#8b98a5)}
.prof-root .p-card .v{font-size:20px;font-weight:600;margin-top:2px}
.prof-root .p-card .v small{font-size:12px;color:var(--dim,#8b98a5);font-weight:400}
.prof-root .guide{background:var(--panel,#151d26);border-left:3px solid #d1495b;border-radius:6px;padding:10px 14px;font-size:12.5px;line-height:1.8}
.prof-root .guide code{background:#0b1015;padding:1px 5px;border-radius:4px;color:var(--acc,#e9a23b)}
.prof-root .p-legend{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;color:#aab4be;margin:6px 0}
.prof-root .p-legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.prof-root .compo{margin:8px 0 16px}
.prof-root .compo .row{display:flex;align-items:center;gap:10px;margin:5px 0}
.prof-root .compo .name{width:210px;font-size:12px;color:#aab4be;flex:none}
.prof-root .compo .stack{flex:1;height:22px;display:flex;border-radius:5px;overflow:hidden;background:#0b1015;margin:0}
.prof-root .compo .stack>i{display:block;height:100%}
.prof-root .compo .tot{width:110px;text-align:right;font-size:12px;color:var(--dim,#8b98a5);flex:none;font-variant-numeric:tabular-nums}
.prof-root .tl{height:20px;display:flex;border-radius:4px;overflow:hidden;background:#0b1015;margin:2px 0 10px}
.prof-root .tl>i{display:block;height:100%}
.prof-root .tl>i:hover{filter:brightness(1.4)}
.prof-root .tlname{font-size:12px;color:#aab4be;margin:8px 0 0}
.prof-root button.p-btn{background:#1d2733;color:#c7d2dd;border:1px solid #2b3440;border-radius:6px;padding:3px 10px;font-size:11.5px;cursor:pointer;margin:0 6px 8px 0}
.prof-root button.p-btn:hover{background:#26313f}
/* ---- excel-like tree table ---- */
.prof-root table.tg{table-layout:fixed;width:100%;border-collapse:collapse;font-size:12px;margin:0;
  border:1px solid #33414f;background:#111820;display:table}
.prof-root table.tg thead th{position:sticky;top:0;z-index:2;background:#1a2530;color:#9fb4c8;font-weight:600;
  font-size:11.5px;padding:7px 8px;text-align:left;min-width:0;border:0;border-bottom:1px solid #3a4a5c;border-right:1px solid #2a3846;white-space:nowrap}
.prof-root table.tg td{padding:4px 8px;min-width:0;border:0;border-bottom:1px solid var(--line2,#1b2430);border-right:1px solid #222d39;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;vertical-align:middle}
.prof-root table.tg tbody tr:nth-child(even) td{background:inherit}
.prof-root table.tg tbody tr:hover td{background:#1b2531}
.prof-root table.tg td.num{text-align:right;font-variant-numeric:tabular-nums}
.prof-root table.tg td.name{white-space:nowrap}
.prof-root .car{display:inline-block;width:14px;color:#5b6b7c;cursor:pointer}
.prof-root .p-dot{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;vertical-align:0}
.prof-root tr.lv0 td{background:#18222d;font-weight:600}
.prof-root tr.lv1 td{background:#141d26;font-weight:600}
.prof-root tr.lv2 td{background:#121a22;font-weight:600}
.prof-root tr.lv4 td{color:#c2ccd6}
.prof-root .bar{height:7px;background:#0b1015;border-radius:4px;overflow:hidden;min-width:48px}
.prof-root .bar>b{display:block;height:100%}
.prof-root .cellbar{display:flex;align-items:center;gap:8px}
.prof-root .cellbar .bar{flex:1}
.prof-root .cellbar span{flex:none;width:48px;text-align:right;font-variant-numeric:tabular-nums;font-size:11px;color:var(--dim,#8b98a5)}
.prof-root .p-warn{color:var(--acc,#e9a23b)}
.prof-root .dim{color:var(--dim,#8b98a5)}
.prof-root .red{color:#ff8a9a}
""".strip()

PROF_JS = """(function(){
  document.querySelectorAll('.prof-root').forEach(function(root){
    if(root.dataset.tgBound) return;
    root.dataset.tgBound='1';
    var t=root.querySelector('table.tg');
    if(!t) return;
    function setOpen(tr,open){
      tr.dataset.open=open?'1':'0';
      var c=tr.querySelector('.car');
      if(c) c.textContent=open?'▾':'▸';
      var kids=t.querySelectorAll('tbody tr[data-parent="'+tr.dataset.id+'"]');
      kids.forEach(function(k){k.hidden=!open;if(!open)setOpen(k,false);});
    }
    t.addEventListener('click',function(e){
      var tr=e.target.closest('tr[data-id]');
      if(!tr||tr.dataset.has!=='1') return;
      setOpen(tr,tr.dataset.open!=='1');
    });
    root.querySelectorAll('button[data-tg-all]').forEach(function(btn){
      btn.addEventListener('click',function(){
        var open=btn.dataset.tgAll==='1';
        t.querySelectorAll('tbody tr[data-level]').forEach(function(tr){
          var lv=+tr.dataset.level;
          tr.hidden=open?false:(lv>0);
          var c=tr.querySelector('.car');
          if(c&&tr.dataset.has==='1') c.textContent=open?'▾':'▸';
          tr.dataset.open=open?'1':'0';
        });
      });
    });
  });
})();"""


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    src = sys.argv[1]
    outp = _opt("-o", "report.html")
    gap = float(_opt("--gap-us", "1500"))
    title = _opt("--title", f"Prof 模型结构与算子耗时分析 · {getattr(P, 'TITLE', P.NAME)}")
    subtitle_custom = _opt("--subtitle")

    seqs, steps, busy = build(src, gap=gap)
    metas = {k: row_meta(k, v) for k, v in seqs.items()}

    def avg(xs):
        return sum(xs) / len(xs) if xs else 0.0

    layer_counts = {"linear": G_LAYERS, "full": F_LAYERS}
    n_pre, n_dec = len(steps["prefill"]), len(steps["decode"])
    win_parts = []
    if n_pre:
        win_parts.append(f"{n_pre} prefill step")
    if n_dec:
        win_parts.append(f"{n_dec} decode step")
    subtitle = subtitle_custom or (
        f'数据 <span class="mono">{esc(Path(src).name)}</span> · '
        f'profile <span class="mono">{esc(P.NAME)}</span>（{LAYERS} 层）· '
        f'窗口 = {" + ".join(win_parts) if win_parts else "无完整 step"}'
    )

    B = []
    A = B.append
    A('<div class="prof-root">')
    A(f"<h1>{esc(title)}</h1>")
    A(f'<div class="sub">{subtitle}</div>')

    A('<div class="p-cards">')
    for k, v, u, extra in (("prefill step wall", avg(steps["prefill"]) / 1000, "ms", ""),
                           ("prefill kernel busy", avg(busy["prefill"]) / 1000, "ms", ""),
                           ("decode step wall", avg(steps["decode"]) / 1000, "ms", ""),
                           ("decode kernel busy", avg(busy["decode"]) / 1000, "ms", "多流重叠")):
        note = f" · {extra}" if extra and v > 0 else ""
        A(f'<div class="p-card"><div class="k">{k}</div><div class="v">{v:.1f}<small> {u}{note}</small></div></div>')
    A("</div>")

    A('<h2>读表方式</h2><div class="guide">'
      '一行 = NPU 的一次 task 派发，不是数学算子：<b>融合</b>（1 行 = 多算子，如 <code>DispatchFFNCombine</code>、'
      '<code>MatmulReduceScatterV2</code>、<code>split_qkv_rmsnorm_mrope</code>，核为 MIX_AIC/MIX_AIV）；'
      '<b>拆分</b>（1 个 collective = 2 行：<code>xxxAicpuKernel</code> AI_CPU 下发 + <code>hcom_xxx</code> COMMUNICATION 搬数，耗时不可相加）；'
      '<b>多核</b>（<code>blk</code> = 并行核数）。decode 表来自 aclgraph 回放，边界可能有 ±1 task 抖动。'
      '<br>下方主表为 <b>Excel 式树形表</b>：点任意父行展开/收起，列定宽对齐；层级 = Step → 层类 → 功能块 → 子阶段 → 算子。</div>')

    # composition bars
    A('<h2>层内构成（代表层，按功能块着色）</h2><div class="p-legend">')
    for grp, (color, label) in GROUPS.items():
        A(f'<span><i style="background:{color}"></i>{esc(label)}</span>')
    A('</div><div class="sub dim" style="font-size:11.5px;margin:-4px 0 10px">'
      '按 task 时间和计——同一次 collective 的 AI_CPU 下发与 hcom 搬数两行都会计入，'
      '所以“通信”段比按单次 collective 计略高。悬停色段查看明细。</div><div class="compo">')
    for key in (("prefill", "linear"), ("prefill", "full"), ("decode", "linear"), ("decode", "full")):
        if key not in seqs:
            continue
        seq, meta = seqs[key], metas[key]
        total = sum(x[1] for x in seq) or 1.0
        per = defaultdict(float)
        for i, x in enumerate(seq):
            per[meta[i][1]] += x[1]
        short_name = TITLES.get(key, f"{key[0]} {key[1]}").split("（")[0]
        A(f'<div class="row"><div class="name">{esc(short_name)}</div><div class="stack">')
        for grp, (color, label) in GROUPS.items():
            w = per.get(grp, 0.0)
            if w > 0:
                A(f'<i style="width:{w/total*100:.2f}%;background:{color}" '
                  f'title="{esc(label)}: {w:.1f} us ({w/total*100:.1f}%)"></i>')
        A(f'</div><div class="tot">{total:,.0f} us</div></div>')
    A("</div>")

    # timeline strips
    A("<h2>层内执行序时间条（悬停查看 task）</h2>")
    for key in (("prefill", "linear"), ("prefill", "full"), ("decode", "linear"), ("decode", "full")):
        if key not in seqs:
            continue
        seq, meta = seqs[key], metas[key]
        total = sum(x[1] for x in seq) or 1.0
        A(f'<div class="tlname">{esc(TITLES.get(key, str(key)))} · {total:,.0f} us</div><div class="tl">')
        for i, x in enumerate(seq):
            color = GROUPS[meta[i][1]][0]
            A(f'<i style="width:{x[1]/total*100:.3f}%;background:{color}" '
              f'title="#{i} {esc(x[2])} [{esc(meta[i][0])}] {x[1]:.1f}us {esc(x[3])} blk={esc(x[4])}"></i>')
        A("</div>")

    # excel-like treegrid
    A("<h2>执行序树形表（Excel 式：单表、多级折叠、列对齐）</h2>")
    A('<div class="sub" style="margin-bottom:8px">'
      '<button type="button" class="p-btn" data-tg-all="1">全部展开</button>'
      '<button type="button" class="p-btn" data-tg-all="0">全部收起</button>'
      '占比 = 占父级（层内阶段/算子占该层；层占该 step 的 kernel busy）</div>')
    A('<table class="tg" id="tg"><colgroup>'
      '<col style="width:33%"><col style="width:23%"><col style="width:11%"><col style="width:5%">'
      '<col style="width:9%"><col style="width:13%"><col style="width:6%"></colgroup>'
      '<thead><tr><th>层级 / 名称</th><th>说明</th><th>核</th><th>blk</th><th>耗时 us</th><th>占比（层内）</th><th>累计</th></tr></thead><tbody>')

    rid = 0
    for cls in ("prefill", "decode"):
        if not steps.get(cls):
            continue
        sw, sb = avg(steps[cls]) / 1000, avg(busy[cls]) / 1000
        busy_avg = avg(busy[cls]) or 1.0
        rid += 1
        srow_id = f"r{rid}"
        A(f'<tr class="lv0" data-id="{srow_id}" data-parent="" data-level="0" data-open="1" data-has="1">'
          f'<td class="name" style="padding-left:8px"><span class="car">▾</span><b>{cls.capitalize()} step</b></td>'
          f'<td class="dim">wall {sw:.1f} ms · kernel busy {sb:.1f} ms · {len(steps[cls])} 个完整 step</td>'
          f'<td></td><td></td><td class="num">{avg(busy[cls]):,.1f}</td>'
          f'<td><div class="cellbar"><div class="bar"><b style="width:100%;background:#3f5b74"></b></div><span>100%</span></div></td><td></td></tr>')
        for lc in ("linear", "full"):
            key = (cls, lc)
            if key not in seqs:
                continue
            seq = seqs[key]
            total = sum(x[1] for x in seq) or 1.0
            nl = layer_counts.get(lc, LAYERS) or LAYERS
            wall = (seq[-1][0] + seq[-1][1] - seq[0][0]) / 1000
            step_contrib = total * nl
            rid += 1
            lrow_id = f"r{rid}"
            A(f'<tr class="lv1" data-id="{lrow_id}" data-parent="{srow_id}" data-level="1" data-open="1" data-has="1">'
              f'<td class="name" style="padding-left:26px"><span class="car">▾</span>'
              f'<b>{esc(TITLES.get(key, str(key)))}</b></td>'
              f'<td class="dim">wall {wall:.3f} ms · {nl} 层/step → 本 step 合计 ≈{step_contrib/1000:.1f} ms</td>'
              f'<td></td><td></td><td class="num">{total:,.1f}</td>'
              f'<td><div class="cellbar"><div class="bar"><b style="width:{min(step_contrib/busy_avg*100,100):.1f}%;background:#7d98b3"></b></div>'
              f'<span>{step_contrib/busy_avg*100:.0f}%</span></div></td><td></td></tr>')
            for bname, bgrp, stages in TREE[key]:
                ranges = [(a, b) for (_l, _g, rg) in stages for (a, b) in rg]
                bsum = sum(x[1] for i, x in enumerate(seq) if any(a <= i <= b for a, b in ranges))
                bops = sum(min(b, len(seq) - 1) - a + 1 for a, b in ranges if a < len(seq))
                rid += 1
                brow_id = f"r{rid}"
                A(f'<tr class="lv2" data-id="{brow_id}" data-parent="{lrow_id}" data-level="2" data-open="0" data-has="1">'
                  f'<td class="name" style="padding-left:44px"><span class="car">▸</span>'
                  f'<span class="p-dot" style="background:{GROUPS[bgrp][0]}"></span><b>{esc(bname)}</b></td>'
                  f'<td class="dim">{len(stages)} 个子阶段 · {bops} 个算子</td>'
                  f'<td></td><td></td><td class="num">{bsum:,.1f}</td>'
                  f'<td><div class="cellbar"><div class="bar"><b style="width:{bsum/total*100:.1f}%;background:{GROUPS[bgrp][0]}"></b></div>'
                  f'<span>{bsum/total*100:.1f}%</span></div></td><td></td></tr>')
                for label, grp, rg in stages:
                    ssum = sum(x[1] for i, x in enumerate(seq) if any(a <= i <= b for a, b in rg))
                    idxs = [i for a, b in rg for i in range(a, min(b, len(seq) - 1) + 1)]
                    if not idxs:
                        continue
                    rid += 1
                    strow_id = f"r{rid}"
                    types = []
                    for i in idxs:
                        if seq[i][2] not in types:
                            types.append(seq[i][2])
                    tprev = " / ".join(types[:3]) + (" …" if len(types) > 3 else "")
                    A(f'<tr class="lv3" data-id="{strow_id}" data-parent="{brow_id}" data-level="3" data-open="0" data-has="1" hidden>'
                      f'<td class="name" style="padding-left:62px"><span class="car">▸</span>'
                      f'<span class="p-dot" style="background:{GROUPS[grp][0]}"></span>{esc(label)}</td>'
                      f'<td class="dim" title="{esc(tprev)}">{len(idxs)} 个算子 · {esc(tprev)}</td>'
                      f'<td></td><td></td><td class="num">{ssum:,.1f}</td>'
                      f'<td><div class="cellbar"><div class="bar"><b style="width:{ssum/total*100:.1f}%;background:{GROUPS[grp][0]}"></b></div>'
                      f'<span>{ssum/total*100:.1f}%</span></div></td><td></td></tr>')
                    smax = max(seq[i][1] for i in idxs) or 1.0
                    for i in idxs:
                        t, core, blk, dur = seq[i][2], seq[i][3], seq[i][4], seq[i][1]
                        cum_row_local = sum(seq[j][1] for j in range(0, i + 1))
                        rid += 1
                        A(f'<tr class="lv4" data-id="r{rid}" data-parent="{strow_id}" data-level="4" data-open="0" data-has="0" hidden>'
                          f'<td class="name mono" style="padding-left:80px"><span class="car"></span>{i:>3d} {esc(t)}</td>'
                          f'<td class="dim"></td><td class="mono dim">{esc(core)}</td><td class="num dim">{esc(blk)}</td>'
                          f'<td class="num">{dur:.2f}</td>'
                          f'<td><div class="cellbar"><div class="bar"><b style="width:{dur/smax*100:.1f}%;background:{GROUPS[grp][0]}"></b></div>'
                          f'<span>{dur/total*100:.1f}%</span></div></td>'
                          f'<td class="num dim">{cum_row_local:,.1f}</td></tr>')
    A("</tbody></table>")
    A(f"<script>{PROF_JS}</script>")
    A('<div class="sub dim" style="margin-top:16px">口径提示：单 rank 采集；profiling 开销会放大 wall，'
      '不作正式性能成绩；融合算子内部不可再拆；代表层与跨层平均可能相差 ±10%。</div>')
    A("</div>")

    body_html = "\n".join(B)
    full_html = (
        f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{esc(title)}</title><style>\n'
        f':root{{--bg:#0f1419;--panel:#151d26;--line:#26313f;--line2:#1b2430;--txt:#d8dee9;--dim:#8b98a5;--acc:#e9a23b}}\n'
        f'body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;margin:0;background:var(--bg);color:var(--txt)}}\n'
        f'.wrap{{max-width:1360px;margin:0 auto;padding:24px 20px 70px}}\n'
        f'/* PROF_CSS_START */\n{PROF_CSS}\n/* PROF_CSS_END */\n'
        f'</style></head><body><div class="wrap">\n'
        f'<!-- PROF_BODY_START -->\n{body_html}\n<!-- PROF_BODY_END -->\n'
        f'</div></body></html>'
    )
    Path(outp).write_text(full_html, encoding="utf-8")
    print(f"written {outp}: {len(full_html)} bytes")


if __name__ == "__main__":
    main()
