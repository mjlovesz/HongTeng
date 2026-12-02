# profiling：采集、解析、报告

两种 prof 要采：device 侧看算子耗时，host 侧看服务链路。两种合在一起看，才能把端到端指标拆到具体的代码路径。

## device profiling（torch_npu）

采集和解析都在容器内做。宿主机没有完整的 CANN 环境。

1. **起服务时带 profiler 配置。** 没带的话，开窗接口返回 404。
2. **等就绪。** 健康检查返回 200。
3. **预热。** 至少 5 个请求。
4. **开窗，发请求，关窗。** 开窗和关窗两个接口都要带 `Content-Type: application/json`。
5. **解析。** torch_npu 的产物要解析两次：先用分析脚本把 `*_ascend_pt` 目录变成 `ASCEND_PROFILER_OUTPUT/`，再用 msprof 导出。输出目录指错层级时，只会写出一个 export.log。
6. **聚合。** 解析出算子统计、算子明细、接口统计这几张表，再按算子聚合。

采集配置要用 Level 1 加上流水线利用率。否则导出的表只有 9 列，算子统计表不会生成。细节见 CANNBot 的 `model-infer-profiling`。

### 开窗策略

| 目的 | 顺序 | 为什么 |
|---|---|---|
| 必须采到 prefill | 预热，开窗，发正式请求 | 请求到达就触发 prefill，必然落在窗口内 |
| 看稳态 decode 的算子占比 | 压测跑约 20 秒，开窗，采 2 到 4 秒 | 覆盖多步 decode，分布更稳 |

步数上限数的是步，不是秒。按单步耗时换算。

### 判读

- prefill 步的判据：模型执行的耗时明显大于 decode 步。阈值按项目的实际数值定。
- 区分四种时间：kernel 累计、host 时间、设备跨度、等待。
- 不把多张卡的累计时间相加当成请求时延。

## host profiling（service_host_profiling）

它给出请求到达、入队、调度、模型执行、首 token 的整条链路。用来把 TTFT 直接拆开。它看不到 KV 传输。传输要在连接器里手动打点。

前提，缺一个就白跑：

- 容器里装的是带 `control` 子命令的版本。旧版本只有导出和合并，没有控制面。
- hook 的安装要能重试。worker 进程启动后才导入框架，一次性的定时安装会漏装。
- 控制面的命令在容器内发。控制块在 `/dev/shm`，跨容器的命名空间看不见。
- 用库自带的 `control on` 和 `control off`，不自造采集开关。
- 输出目录在启动前导出。缺了会静默返回，不生效也不报错。
- 全图模式下 Python 层的 span 会被折叠，只能采到模型外的 span。
- 控制块有进程数上限。历史重启累积满了会报错，要先清控制块。
- span 的属性字段名是 `args`，不是 `attrs`。解析前核对。

## 合并与打包

先把 host span 和 device 算子按时间轴合并，再打包。包里带 `cmd/` 和 `RESULT.md`。

## 两个 HTML 报告工具

| 工具 | 输入 | 输出 | 用来回答 |
|---|---|---|---|
| `ascend-prof-html-report` | `kernel_details.csv` 或 `op_summary_*.csv`，加模型结构 | 模型结构 × 执行序 × 算子耗时的树表 | 时间花在哪一层、哪个功能块、哪个算子 |
| `model-infer-perf-breakdown` | `kernel_details.csv` 加 `trace_view.json`，加模型结构的口头描述 | 每层 wall 和 bubble 的中位数，异常层 | 哪一层抖，空泡在哪 |

`ascend-prof-html-report` 的交付目录是 `prof_<tag>/`，含 `report.html`、`RESULT.md`、`data/`、`cmd/`。整个目录放进实验的 `prof/` 下。

它的两个注意点：`breakdown.py` 有参数个数不一致的问题；`make_html.py` 把标题和层数写死。详见 `roles/fo/model.md`。

## 算子级对标

单算子和标杆对比，用 CANNBot 的 `torch-ops-profiler`。标准可比的上板计时，用 `ops-profiling`。

## 采 prof 时的性能数

采 prof 会拖慢服务。这时的性能数只用于归因，不作正式成绩。正式成绩在 profiler 关闭时单独测。
