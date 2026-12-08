# 模型结构与耗时地图（SE 用）

模型结构与耗时地图由 SE 在 SE 整体分析里做。本文件是它的做法。

地图错了，后面每个方向的分析都会错。所以宁可少下结论，也要保证结构和数字对得上。采了 prof 才有算子级耗时；没有 prof 时只给结构和逐点推导，不给算子级结论。

SE 只读本地 prof 副本，不连远端。

## 产出放在哪里

- 交互式树表 HTML：`<项目目录>/trials/<基线试次>/prof/prof_<tag>/report.html`。
- 结构报告：可作为 SE 整体分析报告的一节，或者单独写 `<项目目录>/reports/模型结构报告.md`；两种都在报告里写 HTML 的路径。
- 模板：`templates/模型结构报告.md`。

## 没有采 prof 时

基线没采 prof，就没有 `kernel_details.csv`。只做结构和逐点推导：

- 读 `config.json`、forward 源码、服务日志和基线逐点原始轮次，写清层数、层类型、每层功能块和执行序。
- 给每层的调用次数（按结构算，不是 kernel 计数）和“结构上的耗时候选”排序，标明未定论。
- 不写算子级耗时，不假装有 timeline。报告里写“HTML prof 报告：未采，无”，并写清缺 prof 对结论的限制。

## 怎么做

基线在跑的时候就可以先开工：读模型 `config.json` 和 forward 源码做静态结构梳理。等 `kernel_details.csv` 同步回本地后补齐下面几步。

1. **读 CSV 并探测。** 跑 `python -I scripts/prof_report/prof_csv.py <kernel_details.csv>` 确认列映射和单位，再跑 `python -I scripts/prof_report/autodetect.py <kernel_details.csv> --json autodetect.json` 拿锚点候选和层数投票。细节见 `knowledge/prof-report/csv-and-segmentation.md`。
2. **定结构，不靠猜。** 读模型的 `config.json` 和 forward 源码，确定层数、层类型、每层的功能块和执行顺序，与 autodetect 证据互证。只凭算子名推断结构是不允许的。
3. **写或复用 profile。** 已有同结构模型可直接用 `scripts/prof_report/profiles/` 里的 profile（如 `qwen3_5_moe_48l`）；新模型先用 `autodetect.py --emit-profile <name>` 出草稿，再跑 `layer_order.py` 取代表层逐 task 序列，把行号段填进 `TREE`。示例见 `knowledge/prof-report/qwen3_5_48l-example.md`。
4. **生成交互式 HTML 报告。** 跑 `python -I scripts/prof_report/make_html.py <kernel_details.csv> -o report.html --profile <name>`，产出 `prof_<tag>/`（含 `report.html`、`RESULT.md`、`data/`、`cmd/`），整目录放进基线试次的 `prof/` 下。报告必须包含：
   - Prefill / Decode step wall 与 kernel busy 卡片；
   - 读表方式说明；
   - 层内构成水平堆叠色条（按功能块着色、悬停看耗时占比）；
   - 层内执行序时间条（逐 task 着色、悬停看算子详情）；
   - Excel 式单表 5 级折叠树形表（Step → 层类 → 功能块 → 子阶段 → 算子，列定宽对齐、sticky 表头、全部展开/收起）。
5. **做逐层拆解与校验。** 用 `scripts/prof_report/breakdown.py` 看跨层平均聚合，用 `model-infer-perf-breakdown` 找抖动层和空泡。锚点算子数量必须等于“层数 × 步数”。HTML 生成后按 `knowledge/prof-report/verify-in-browser.md` 在浏览器做列宽对齐与折叠展开断言。
6. **写进 SE 整体分析。** 耗时地图的结论放在 SE 整体分析报告的第一节：各段占比、主要瓶颈、每个方向的耗时机。HTML 的路径写在同一节。

## 常用工具

| 用途 | 工具 |
|---|---|
| 结构 × 执行序 × 算子耗时 HTML 树表 | 内置 `scripts/prof_report/`（`prof_csv.py` / `autodetect.py` / `layer_order.py` / `breakdown.py` / `make_html.py`） |
| 逐层 wall / bubble 与异常层 | `model-infer-perf-breakdown` |
| 算子达成率、空泡、通算重叠 | `msagent-profiler-breakdown` |
| 采集规范，知道数据怎么来的 | `model-infer-profiling` |
| 芯片算力和带宽，用来判受限类型 | `npu-arch` |
| GE 图的显存和流 | `ge-memory-analysis`、`ge-stream-log-analysis` |
