"""本地对话服务器：子代理之间经 MCP 互传消息。

子代理之间不能直接对话，也不能自己 fork。Reviewer 和 FO 的方案对话、进展跟踪、SE 报告下发、
Executor 的发请求任务，都走这里：一方把消息写进房间，另一方经 MCP 工具读。

引擎不连这个服务器。引擎只读项目目录 dialog/ 下的记录文件（一条一行 JSON，只追加），
把「有提问没人答」「有发请求任务待派」写进 next 和 status，主会话据此派 FO 对话分身和 Executor。
注册表只有一个写入口，所以对话服务器不碰 state.db，也不记交互链。

    python -I engine/cli.py dialog --project <项目目录> [--port 端口]    主会话在后台起
    python -I engine/mcp_dialog.py                                       MCP 入口，注册到宿主的 MCP 配置里

HTTP 接口（只听 127.0.0.1，请求体和响应都是 JSON）：
  GET  /health
  POST /post       {room, from, kind, text, to, decision, ref}
  POST /read       {room, since}
  POST /wait       {room, since, seconds}      长轮询，最多等 45 秒；有新消息或房间有结论就返回
  POST /rooms
  POST /shutdown

房间名就是试次编号（t005），基线相关的对话用 baseline。服务器的地址写在 ~/.hongteng/dialog.json，
MCP 入口从那里找；测试可以用环境变量 HONGTENG_DIALOG_POINTER 换个位置。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from engine import util

KINDS = ("open", "join", "leave", "question", "answer", "note", "suggestion", "se_report", "decision",
         "exec_request", "exec_result")
DECISIONS = ("accept", "adjust", "reject", "continue", "stop")
ROOM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MAX_WAIT = 45.0
MAX_TEXT = 20000
IDLE_EXIT_MINUTES = 240.0


class DialogError(Exception):
    pass


# ---------------- 记录文件：引擎和 web 只读这里 ----------------

def check_room(room):
    if not isinstance(room, str) or not ROOM_RE.match(room):
        raise DialogError("房间名要是 1 到 64 位的字母、数字、点、下划线、短横线：" + str(room))


def rooms_dir(root) -> Path:
    return Path(root) / "dialog"


def read_room(root, room) -> list:
    """一个房间的全部消息，按先后。坏了的行跳过。"""
    p = rooms_dir(root) / (str(room) + ".jsonl")
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def append(root, room, msg) -> dict:
    """追加一条。调用方负责加锁。"""
    check_room(room)
    msgs = read_room(root, room)
    d = rooms_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    row = {"id": (msgs[-1]["id"] if msgs else 0) + 1, "at": util.now()}
    row.update({k: v for k, v in msg.items() if v is not None})
    with (d / (room + ".jsonl")).open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def room_state(root, room) -> dict:
    msgs = read_room(root, room)
    dec = next((m for m in reversed(msgs) if m.get("kind") == "decision"), None)
    return {"room": room, "n": len(msgs), "last_at": msgs[-1]["at"] if msgs else None,
            "last_id": msgs[-1]["id"] if msgs else 0, "decided": dec is not None,
            "decision": dec.get("decision") if dec else None}


def list_rooms(root) -> list:
    d = rooms_dir(root)
    return [room_state(root, p.stem) for p in sorted(d.glob("*.jsonl"))] if d.is_dir() else []


def need_stand_in(root, room, now=None, stale_minutes=10.0) -> bool:
    """房间里最后一个往来事件是没人答的提问：要派一个 FO 对话分身。

    提问之后分身进来了（join）却一直不答，过了 stale_minutes 分钟也算要再派一个。
    """
    ev = [m for m in read_room(root, room)
          if m.get("kind") in ("question", "answer", "join", "leave", "decision")]
    if not ev:
        return False
    last = ev[-1]
    if last["kind"] == "question":
        return True
    if last["kind"] == "join" and len(ev) >= 2 and ev[-2]["kind"] == "question":
        try:
            return util.minutes_between(last["at"], now or util.now()) >= stale_minutes
        except (TypeError, ValueError):
            return False
    return False


def exec_pending(root, room) -> bool:
    """房间里最后一个往来事件是发请求的任务，还没人交结果。"""
    ev = [m for m in read_room(root, room) if m.get("kind") in ("exec_request", "exec_result")]
    return bool(ev) and ev[-1]["kind"] == "exec_request"


def status(ctx) -> dict:
    """给 next 和 status 用。只读记录文件，不连服务器。"""
    rooms = list_rooms(ctx.root)
    return {"rooms": len(rooms),
            "need_stand_in": [r["room"] for r in rooms if need_stand_in(ctx.root, r["room"])],
            "exec_pending": [r["room"] for r in rooms if exec_pending(ctx.root, r["room"])]}


# ---------------- 服务器 ----------------

class Store:
    """一个项目一个。进程内一把锁：编号连着加，等的人能被叫醒。"""

    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)
        self.last_hit = time.monotonic()
        self.stopping = False

    def post(self, body) -> dict:
        room, kind = body.get("room"), body.get("kind")
        check_room(room)
        if kind not in KINDS:
            raise DialogError("kind 只能是 " + "、".join(KINDS))
        text = body.get("text") or ""
        if not isinstance(text, str):
            raise DialogError("text 要是字符串")
        if len(text) > MAX_TEXT:
            raise DialogError("消息太长，最多 %d 字" % MAX_TEXT)
        frm = body.get("from")
        if not isinstance(frm, str) or not frm.strip():
            raise DialogError("from 要写你是谁，例如 Reviewer、FO（vllm）、FO 对话分身（vllm）、Executor")
        decision = body.get("decision")
        if kind == "decision" and decision not in DECISIONS:
            raise DialogError("结论只能是 " + "、".join(DECISIONS))
        if kind == "question" and not (isinstance(body.get("to"), str) and body["to"].strip()):
            raise DialogError("提问要写 to：问谁，例如 FO（vllm）")
        with self.lock:
            row = append(self.root, room, {"from": frm.strip(), "to": body.get("to"), "kind": kind, "text": text,
                                           "decision": decision, "ref": body.get("ref")})
            self.wake.notify_all()
        return dict(row, room=room)

    def read(self, body) -> dict:
        room = body.get("room")
        check_room(room)
        try:
            since = int(body.get("since") or 0)
        except (TypeError, ValueError):
            raise DialogError("since 要是整数")
        with self.lock:
            msgs = [m for m in read_room(self.root, room) if m["id"] > since]
            return dict(room_state(self.root, room), messages=msgs)

    def wait(self, body) -> dict:
        try:
            seconds = min(max(float(body.get("seconds") or MAX_WAIT), 1.0), MAX_WAIT)
        except (TypeError, ValueError):
            raise DialogError("seconds 要是秒数")
        deadline = time.monotonic() + seconds
        room = body.get("room")
        check_room(room)
        try:
            since = int(body.get("since") or 0)
        except (TypeError, ValueError):
            raise DialogError("since 要是整数")
        with self.lock:
            while True:
                msgs = [m for m in read_room(self.root, room) if m["id"] > since]
                st = room_state(self.root, room)
                if msgs or st["decided"] or time.monotonic() >= deadline:
                    return dict(st, messages=msgs)
                self.wake.wait(timeout=min(5.0, max(0.1, deadline - time.monotonic())))


def _handler(store: Store, project: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            store.last_hit = time.monotonic()
            if self.path.split("?")[0] == "/health":
                self._json(200, {"ok": True, "project": project, "rooms": len(list_rooms(store.root))})
            else:
                self._json(404, {"ok": False, "error": "没有这个接口"})

        def do_POST(self):
            store.last_hit = time.monotonic()
            path = self.path.split("?")[0]
            try:
                if self.headers.get_content_type() != "application/json":
                    raise DialogError("请求体要是 JSON")
                n = int(self.headers.get("Content-Length") or 0)
                if n > (1 << 20):
                    raise DialogError("请求体太大")
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise DialogError("请求体要是 JSON 对象")
                if path == "/post":
                    out = store.post(body)
                elif path == "/read":
                    out = store.read(body)
                elif path == "/wait":
                    out = store.wait(body)
                elif path == "/rooms":
                    out = {"rooms": list_rooms(store.root)}
                elif path == "/shutdown":
                    store.stopping = True
                    out = {"stopping": True}
                else:
                    raise DialogError("没有这个接口")
                self._json(200, dict(out, ok=True))
            except DialogError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
            except (ValueError, TypeError) as ex:
                self._json(400, {"ok": False, "error": "请求不对：" + str(ex)})

    return Handler


class DialogServer:
    def __init__(self, root, port=0):
        self.root = Path(root).resolve()
        self.store = Store(self.root)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), _handler(self.store, str(self.root)))
        self.httpd.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def serve(self, idle_exit_minutes=IDLE_EXIT_MINUTES):
        """一直服务。空闲超过 idle_exit_minutes 分钟自己退出，不占着端口。"""
        self.httpd.timeout = 1.0
        try:
            while not self.store.stopping and time.monotonic() - self.store.last_hit < idle_exit_minutes * 60:
                self.httpd.handle_request()  # 没请求时每秒回来看一次：停机请求从处理线程来，要很快被看到
        except OSError:
            pass  # close() 关掉了监听套接字：等请求的那一侧报错退出
        finally:
            try:
                self.httpd.server_close()
            except OSError:
                pass

    def close(self):
        self.store.stopping = True
        self.httpd.server_close()


# ---------------- 指针：服务器地址写在这里，MCP 入口来读 ----------------

def pointer_file() -> Path:
    env = os.environ.get("HONGTENG_DIALOG_POINTER")
    return Path(env) if env else util.state_dir() / "dialog.json"


def read_pointer() -> dict:
    p = pointer_file()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_pointer(url, root) -> None:
    p = pointer_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"url": url, "project": str(Path(root).resolve()), "pid": os.getpid(),
                             "at": util.now()}, ensure_ascii=False), encoding="utf-8")


def request(url, path, body, timeout=10) -> dict:
    """调一次接口。接口报错（ok 为 false）时抛 DialogError。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:  # 400 的正文里带着服务器给的原因
        try:
            body = json.loads(ex.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = {}
        raise DialogError(body.get("error") or "对话服务器返回 %s" % ex.code) from None
    if not out.get("ok", True):
        raise DialogError(out.get("error") or "对话服务器拒绝了请求")
    return out


def health(url) -> dict:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return {}


def start(root, port=0) -> dict:
    """主会话跑 dialog 命令时进来。同一个项目的服务器还在，就直接用它；不在了才起一个新的。"""
    ptr = read_pointer()
    if ptr.get("url") and health(ptr["url"]).get("project") == str(Path(root).resolve()):
        return {"ok": True, "already_running": True, "url": ptr["url"]}
    srv = DialogServer(root, port)
    write_pointer(srv.url, root)
    return {"ok": True, "already_running": False, "url": srv.url, "_server": srv}


def stop() -> dict:
    ptr = read_pointer()
    if not ptr.get("url") or not health(ptr["url"]):
        return {"ok": True, "stopped": False, "reason": "没有在跑的对话服务器"}
    try:
        request(ptr["url"], "/shutdown", {})
    except OSError as ex:
        return {"ok": False, "error": str(ex)}
    return {"ok": True, "stopped": True, "url": ptr["url"]}
