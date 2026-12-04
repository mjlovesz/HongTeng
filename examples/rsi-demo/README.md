# RSI 演示项目

用 `engine/fixtures.py` 的假服务和示例数据走完一遍真实流程：立项 → 内环 → 收口 → 外环 → 完成。
页面由 `engine/webview.py` 从注册表生成，和真实项目用同一个渲染器。

数据是示例量级，不是实测。

## 看页面

直接打开 `project/web/index.html`，或在仓库根目录起静态服务：

```bash
python -m http.server 8791 --bind 127.0.0.1 --directory examples/rsi-demo/project/web
```

- `index.html`：总体进展、当前在做什么、试次、最近事件
- `stages/0..4.html`：每个阶段在干什么、为什么这样做、什么算成功、当前进展
- `trials/<id>.html`：单个试次的卡、预期、门禁、裁定、运行记录
- `about.html`：系统怎么运转、谁在做哪些事、信任区、命令

## 重新生成

```bash
python -I examples/rsi-demo/build.py
```

脚本会先清掉 `project/`、`tasks/`、`skill/`、`heads/`，再用 fixtures 重建，最后调用
`cli.py web` 生成页面。`tasks/` 和 `heads/` 不进 git。

真实项目不用这个脚本：主会话用 `engine/cli.py` 驱动，生成页面用

```bash
python -I .agents/skills/SixAgents/engine/cli.py web --project <项目目录>
```
