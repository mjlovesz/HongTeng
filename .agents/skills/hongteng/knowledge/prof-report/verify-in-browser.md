# HTML 客观校验（浏览器里量，不目测）

前提：file:// 在 ZCode 内置浏览器（IAB）不可导航；先起本地服务：

```bash
cd <report.html 所在目录>
python -m http.server 8788 --bind 127.0.0.1   # 用完记得关：netstat -ano 找 PID + taskkill
```

浏览器侧（browser-use skill，`mcp__node_repl__js`）打开 `http://127.0.0.1:8788/report.html` 后，用 `tab.playwright.evaluate` 跑下面的断言（一次拿全）：

```js
const res = await tab.playwright.evaluate(() => {
  const t = document.getElementById('tg');
  const vis = [...t.querySelectorAll('tbody tr')].filter(r => r.offsetWidth > 0);
  const widths = [...Array(7)].map((_, i) =>
    new Set(vis.map(r => (r.children[i] || {}).offsetWidth || 0)));
  const blk = t.querySelector('tbody tr.lv2[data-has="1"]');
  const id = blk.dataset.id;
  const kids = () => [...t.querySelectorAll(`tbody tr[data-parent="${id}"]`)]
    .filter(k => k.offsetWidth > 0).length;
  const before = kids();
  blk.click();
  const afterExpand = kids();
  blk.click();
  return {
    visibleRows: vis.length,                       // 期望：2 step + 层数类 + 块数
    widthDistinctPerCol: widths.map(s => s.size),  // 期望：全 1（列对齐）
    overflowX: t.scrollWidth > document.querySelector('.wrap').clientWidth + 2, // 期望 false
    stickyHead: getComputedStyle(t.querySelector('thead th')).position,          // 期望 sticky
    expand: { before, afterExpand },               // 期望：0 → ≥1（展开后子行可见）
  };
});
```

判定标准：

- `widthDistinctPerCol` 全 1、表头列宽与表体一致 → 列对齐（用户最常抱怨的点）
- `overflowX=false`、`stickyHead=sticky`
- 默认可见行数 = 2(step)+层类数+块数，且块行箭头是 ▸（箭头与可见性一致）
- 展开探针：块行点击后子行可见、再点回收

其它注意：

- 用户浏览器若开着旧版页面，改完 `report.html` 后对用户的标签 `reload()` 一次（先 `tabs.list()` 验证 id 再 `tabs.get`）。
- 用户可能用内置浏览器**设计模式**改过本地 HTML（属性面板数值直接写回文件）→ 覆盖生成前先 diff/重读该文件，别盲目覆盖；设计模式改动应回灌到 `make_html.py`/profile，否则下次重生成会丢。
- 模型侧看不到截图时（不支持图像输入），evaluate 测量就是唯一客观手段；两者别重复做。
