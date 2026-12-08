"""MCP 入口：把本地对话服务器的四个工具暴露给子代理。经 stdio 和宿主说话，只依赖标准库。

注册到宿主的 MCP 配置里（命令用绝对路径，解释器同主会话用的 python）：

    {"command": "<python>", "args": ["-I", "<skill目录>/engine/mcp_dialog.py"], "env": {}}

工具（返回都是一段 JSON 文本）：
  dialog_post(room, from, kind, text, to?, decision?)   往房间写一条
  dialog_read(room, since?)                              读编号大于 since 的消息，不等
  dialog_wait(room, since?, seconds?)                    等新消息或房间的结论，最多 45 秒
  dialog_rooms()                                        列出全部房间和有没有结论

服务器的地址从 ~/.hongteng/dialog.json 读。服务器没起来时四个工具都返回 ok 为 false，并写明该由谁起。
除响应外不往 stdout 写任何东西，日志一律走 stderr。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # -I 下不会自动加路径
from engine import dialog as dialog_mod  # noqa: E402

SERVER_INFO = {"name": "hongteng-dialog", "version": "1.0"}
NO_SERVER = ("对话服务器没起来。请主会话在后台跑："
             "python -I engine/cli.py dialog --project <项目目录>")

TOOLS = [
    {"name": "dialog_post",
     "description": "往对话房间写一条消息。房间名就是试次编号（如 t005）。from 写你是谁（Reviewer、FO（vllm）、"
                    "FO 对话分身（vllm）、Strategist、Executor）。kind：open 开场、join 进房间、leave 离开、"
                    "question 提问（to 写问谁）、answer 回答、note 说明、suggestion 微调建议、se_report SE 报告下发、"
                    "decision 结论（decision 写 accept / adjust / reject / continue / stop）、"
                    "exec_request 请 Executor 往某端口发请求、exec_result 发请求的结果。",
     "inputSchema": {"type": "object",
                     "properties": {"room": {"type": "string", "description": "房间名，通常 是试次编号"},
                                    "from": {"type": "string", "description": "你是谁，角色加方向"},
                                    "kind": {"type": "string", "enum": list(dialog_mod.KINDS)},
                                    "text": {"type": "string", "description": "消息正文"},
                                    "to": {"type": "string", "description": "写给谁；提问时必填"},
                                    "decision": {"type": "string", "enum": list(dialog_mod.DECISIONS),
                                                 "description": "kind 为 decision 时必填"}},
                     "required": ["room", "from", "kind", "text"]}},
    {"name": "dialog_read",
     "description": "读房间里编号大于 since 的消息，不等待。每条有 id、at、from、to、kind、text、decision。"
                    "上机、写卡、写报告这类步骤边界，以及每次本地计时醒来，都用它看一眼有没有新消息或结论。",
     "inputSchema": {"type": "object",
                     "properties": {"room": {"type": "string"},
                                    "since": {"type": "integer", "description": "只读比它大的编号；第一次填 0"}},
                     "required": ["room"]}},
    {"name": "dialog_wait",
     "description": "等房间里的新消息或结论，最多等 seconds 秒（上限 45）。有新消息、或房间已有结论就提前返回；"
                    "等到头返回空的 messages。对话分身用它等提问。",
     "inputSchema": {"type": "object",
                     "properties": {"room": {"type": "string"},
                                    "since": {"type": "integer"},
                                    "seconds": {"type": "integer", "description": "最多等多少秒，默认 45"}},
                     "required": ["room"]}},
    {"name": "dialog_rooms",
     "description": "列出全部对话房间：消息数、最后一条的时间、有没有结论、结论是什么。",
     "inputSchema": {"type": "object", "properties": {}, "required": []}},
]


def _url() -> str:
    ptr = dialog_mod.read_pointer()
    url = ptr.get("url")
    if not url or not dialog_mod.health(url):
        raise dialog_mod.DialogError(NO_SERVER)
    return url


def call(name, args) -> dict:
    args = args if isinstance(args, dict) else {}
    url = _url()
    if name == "dialog_rooms":
        return dict(dialog_mod.request(url, "/rooms", {}), ok=True)
    if name == "dialog_read":
        return dict(dialog_mod.request(url, "/read", {"room": args.get("room"), "since": args.get("since") or 0}), ok=True)
    if name == "dialog_wait":
        return dict(dialog_mod.request(url, "/wait", {"room": args.get("room"), "since": args.get("since") or 0,
                                                      "seconds": args.get("seconds") or dialog_mod.MAX_WAIT},
                                       timeout=dialog_mod.MAX_WAIT + 15), ok=True)
    if name == "dialog_post":
        return dict(dialog_mod.request(url, "/post", {k: args.get(k) for k in
                                                      ("room", "from", "kind", "text", "to", "decision", "ref")}), ok=True)
    raise dialog_mod.DialogError("没有这个工具：" + str(name))


def handle(msg) -> dict:
    """处理一条 JSON-RPC 请求，返回 result。通知（没有 id）返回空。不认识的方法抛 KeyError。"""
    method = msg.get("method")
    if method == "initialize":
        want = (msg.get("params") or {}).get("protocolVersion")
        return {"protocolVersion": want or "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            out, is_err = call(params.get("name"), params.get("arguments")), False
        except dialog_mod.DialogError as ex:
            out, is_err = {"ok": False, "error": str(ex)}, True
        except OSError as ex:
            out, is_err = {"ok": False, "error": "连不上对话服务器：" + str(ex)}, True
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": is_err}
    raise KeyError(method)


def serve(stdin=None, stdout=None) -> int:
    """一行一条 JSON-RPC。批量的逐条回。stdout 只写响应。"""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            msg = None
        for one in (msg if isinstance(msg, list) else [msg]):
            if not isinstance(one, dict):
                _write(stdout, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "请求不是对象"}})
                continue
            try:
                result = handle(one)
            except KeyError:
                if "id" not in one:
                    continue  # 不认识的通知不理
                _write(stdout, {"jsonrpc": "2.0", "id": one.get("id"),
                                "error": {"code": -32601, "message": "方法不支持：" + str(one.get("method"))}})
                continue
            if "id" in one:
                _write(stdout, {"jsonrpc": "2.0", "id": one["id"], "result": result})
    return 0


def _write(stdout, obj) -> None:
    stdout.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    stdout.flush()


if __name__ == "__main__":
    sys.exit(serve())
