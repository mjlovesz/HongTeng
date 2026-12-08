"""本地对话服务器和它的 MCP 入口：HTTP 接口、记录文件、待派状态、stdio 协议、命令行起停。"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from engine import dialog as D
from engine import mcp_dialog as M

ENGINE = Path(__file__).resolve().parents[1]


def rpc(method, params=None, id_=None):
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if id_ is not None:
        msg["id"] = id_
    return msg


def tool(name, **args):
    return rpc("tools/call", {"name": name, "arguments": args}, id_=name)


def answers(stdout: io.BytesIO) -> list:
    return [json.loads(x) for x in stdout.getvalue().decode("utf-8").splitlines() if x.strip()]


def payload(resp) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


class DialogCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.root = self.tmp / "proj"
        self.root.mkdir()
        self._old = os.environ.get("HONGTENG_DIALOG_POINTER")
        os.environ["HONGTENG_DIALOG_POINTER"] = str(self.tmp / "pointer.json")

        def restore():
            if self._old is None:
                os.environ.pop("HONGTENG_DIALOG_POINTER", None)
            else:
                os.environ["HONGTENG_DIALOG_POINTER"] = self._old
        self.addCleanup(restore)


class DialogServerTest(DialogCase):
    def setUp(self):
        super().setUp()
        self.srv = D.DialogServer(self.root, 0)
        self.addCleanup(self.srv.close)
        threading.Thread(target=self.srv.serve, daemon=True).start()

    def post(self, **msg):
        return D.request(self.srv.url, "/post", msg)

    def test_post_read_and_wait(self):
        q = self.post(room="t002", **{"from": "Reviewer", "kind": "question", "to": "FO（vllm）", "text": "预期怎么推的"})
        self.assertEqual((q["ok"], q["id"], q["room"]), (True, 1, "t002"))
        a = self.post(room="t002", **{"from": "FO 对话分身（vllm）", "kind": "answer", "text": "按图前准备占比推的"})
        self.assertEqual(a["id"], 2)
        got = D.request(self.srv.url, "/read", {"room": "t002", "since": 1})
        self.assertEqual([m["id"] for m in got["messages"]], [2])
        self.assertEqual(got["messages"][0]["from"], "FO 对话分身（vllm）")
        self.assertEqual(D.request(self.srv.url, "/read", {"room": "t002", "since": 0})["n"], 2)
        # 等的人被新消息叫醒，不用等到头
        out = {}

        def waiter():
            out["r"] = D.request(self.srv.url, "/wait", {"room": "t002", "since": 2, "seconds": 20}, timeout=30)
        th = threading.Thread(target=waiter)
        th.start()
        time.sleep(0.4)
        self.post(room="t002", **{"from": "Reviewer", "kind": "decision", "text": "逻辑通", "decision": "accept"})
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual([m["kind"] for m in out["r"]["messages"]], ["decision"])
        self.assertEqual((out["r"]["decided"], out["r"]["decision"]), (True, "accept"))
        # 有了结论，等的人立刻返回，哪怕是空的
        t0 = time.monotonic()
        again = D.request(self.srv.url, "/wait", {"room": "t002", "since": 3, "seconds": 30}, timeout=40)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((again["messages"], again["decided"]), ([], True))

    def test_wait_times_out_with_an_empty_list(self):
        self.post(room="t005", **{"from": "Reviewer", "kind": "open", "text": "开始"})
        t0 = time.monotonic()
        out = D.request(self.srv.url, "/wait", {"room": "t005", "since": 1, "seconds": 1}, timeout=10)
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)
        self.assertEqual((out["messages"], out["decided"]), ([], False))
        self.assertLessEqual(D.request(self.srv.url, "/wait", {"room": "t005", "since": 0, "seconds": 999})["n"], 1 << 20)

    def test_post_validates_room_kind_and_identity(self):
        for bad in ({"room": "t 002", "from": "Reviewer", "kind": "note", "text": "x"},
                    {"room": "../x", "from": "Reviewer", "kind": "note", "text": "x"},
                    {"room": "t002", "from": "Reviewer", "kind": "shout", "text": "x"},
                    {"room": "t002", "from": " ", "kind": "note", "text": "x"},
                    {"room": "t002", "from": "Reviewer", "kind": "decision", "text": "x"},
                    {"room": "t002", "from": "Reviewer", "kind": "decision", "text": "x", "decision": "maybe"},
                    {"room": "t002", "from": "Reviewer", "kind": "question", "text": "问谁"},
                    {"room": "t002", "from": "Reviewer", "kind": "note", "text": "x" * (D.MAX_TEXT + 1)}):
            with self.assertRaises(D.DialogError):
                self.post(**bad)
        self.assertEqual(D.list_rooms(self.root), [])  # 被拒的一条都没落盘
        with self.assertRaises(D.DialogError):
            D.request(self.srv.url, "/read", {"room": "t002", "since": "abc"})

    def test_health_rooms_and_unknown_paths(self):
        self.assertEqual(D.health(self.srv.url), {"ok": True, "project": str(self.root.resolve()), "rooms": 0})
        self.post(room="t002", **{"from": "Reviewer", "kind": "question", "to": "FO", "text": "问"})
        self.post(room="t003", **{"from": "FO", "kind": "exec_request", "text": "发 3 条请求"})
        rooms = D.request(self.srv.url, "/rooms", {})["rooms"]
        self.assertEqual([(r["room"], r["n"], r["decided"]) for r in rooms], [("t002", 1, False), ("t003", 1, False)])
        with self.assertRaises(D.DialogError):
            D.request(self.srv.url, "/nope", {})
        self.assertEqual(D.health(self.srv.url + "0"), {})  # 没人听就是空


class DialogFilesTest(DialogCase):
    """引擎和 web 不连服务器，只读记录文件。"""

    def msg(self, room, kind, minutes_ago=0.0, **over):
        row = D.append(self.root, room, dict(kind=kind, **over))
        if minutes_ago:
            p = D.rooms_dir(self.root) / (room + ".jsonl")
            rows = D.read_room(self.root, room)
            import datetime
            at = (datetime.datetime.now().astimezone() - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
            rows[-1]["at"] = at
            p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return row

    def status(self):
        class Ctx:
            pass
        return D.status(type("Ctx", (), {"root": self.root})())

    def test_pending_state_follows_the_room(self):
        self.assertEqual(self.status(), {"rooms": 0, "need_stand_in": [], "exec_pending": []})
        self.msg("t002", "open", **{"from": "Reviewer", "text": "开始"})
        self.msg("t002", "question", **{"from": "Reviewer", "to": "FO（vllm）", "text": "预期怎么推的"})
        self.msg("t003", "exec_request", **{"from": "FO（vllm）", "text": "往 8000 发 3 条"})
        self.assertEqual(self.status(), {"rooms": 2, "need_stand_in": ["t002"], "exec_pending": ["t003"]})
        self.msg("t002", "join", **{"from": "FO 对话分身（vllm）", "text": "进房间"})  # 分身进了房间：不用再派
        self.assertEqual(self.status()["need_stand_in"], [])
        self.msg("t002", "answer", **{"from": "FO 对话分身（vllm）", "text": "按占比推的"})
        self.msg("t002", "suggestion", **{"from": "Reviewer", "to": "FO（vllm）", "text": "把预热调到 200"})
        self.msg("t002", "decision", **{"from": "Reviewer", "text": "", "decision": "adjust"})
        self.msg("t003", "exec_result", **{"from": "Executor", "text": "3 条都 200"})
        self.assertEqual(self.status(), {"rooms": 2, "need_stand_in": [], "exec_pending": []})
        self.assertEqual([r["decision"] for r in D.list_rooms(self.root)], ["adjust", None])

    def test_a_stand_in_that_never_answers_is_flagged_again(self):
        self.msg("t009", "question", minutes_ago=20, **{"from": "Reviewer", "to": "FO", "text": "问"})
        self.msg("t009", "join", minutes_ago=15, **{"from": "FO 对话分身", "text": "进房间"})
        self.assertEqual(self.status()["need_stand_in"], ["t009"])  # 进来 15 分钟还不答：要再派一个
        p = D.rooms_dir(self.root) / "t009.jsonl"
        p.write_text(p.read_text(encoding="utf-8") + "\n不是 JSON 的一行\n\n", encoding="utf-8")
        self.assertEqual(len(D.read_room(self.root, "t009")), 2)  # 坏行跳过
        self.msg("t009", "leave", **{"from": "FO 对话分身", "text": "走了"})
        self.assertEqual(self.status()["need_stand_in"], [])

    def test_append_assigns_ids_and_skips_empty_fields(self):
        a = self.msg("t001", "open", **{"from": "Reviewer", "to": None, "text": "开始"})
        b = self.msg("t001", "note", **{"from": "Strategist", "text": "路径", "ref": "reports/SE整体分析_r1.md"})
        self.assertEqual((a["id"], b["id"]), (1, 2))
        self.assertNotIn("to", a)
        self.assertNotIn("decision", b)
        self.assertTrue((D.rooms_dir(self.root) / "t001.jsonl").is_file())
        self.assertEqual(D.read_room(self.root, "no-such-room"), [])
        with self.assertRaises(D.DialogError):
            self.msg("bad name", "open", **{"from": "x", "text": "y"})


class DialogStartStopTest(DialogCase):
    def test_start_reuses_a_running_server_for_the_same_project(self):
        first = D.start(self.root, 0)
        srv = first.pop("_server")
        self.addCleanup(srv.close)
        threading.Thread(target=srv.serve, daemon=True).start()
        self.assertEqual((first["already_running"], D.read_pointer()["project"]), (False, str(self.root.resolve())))
        again = D.start(self.root, 0)
        self.assertEqual((again["already_running"], again["url"]), (True, srv.url))
        (self.tmp / "other").mkdir()
        other = D.start(self.tmp / "other", 0)  # 别的项目的服务器不共用：指针换到新的
        srv2 = other.pop("_server")
        self.addCleanup(srv2.close)
        self.assertEqual(other["already_running"], False)
        self.assertEqual(D.read_pointer()["project"], str((self.tmp / "other").resolve()))
        srv.close()
        stale = D.start(self.tmp / "other", 0)  # 指针指向的服务器已经不在：重起一个
        srv3 = stale.pop("_server")
        self.addCleanup(srv3.close)
        self.assertEqual(stale["already_running"], False)

    def test_stop(self):
        self.assertEqual(D.stop(), {"ok": True, "stopped": False, "reason": "没有在跑的对话服务器"})
        srv = D.DialogServer(self.root, 0)
        D.write_pointer(srv.url, self.root)
        threading.Thread(target=srv.serve, daemon=True).start()
        time.sleep(0.2)
        self.assertEqual(D.stop()["stopped"], True)
        for _ in range(50):
            if not D.health(srv.url):
                break
            time.sleep(0.1)
        self.assertEqual(D.health(srv.url), {})  # 退出后不再应答，端口还给了系统


class McpProtocolTest(DialogCase):
    def run_proto(self, lines, env=None):
        if env is not None:
            p = subprocess.Popen([sys.executable, "-I", str(ENGINE / "mcp_dialog.py")], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            out, _ = p.communicate("\n".join(json.dumps(x, ensure_ascii=False) for x in lines).encode("utf-8"), timeout=30)
            self.assertEqual(p.returncode, 0)
            return [json.loads(x) for x in out.decode("utf-8").splitlines() if x.strip()]

        stdin = io.BytesIO("\n".join(json.dumps(x, ensure_ascii=False) for x in lines).encode("utf-8") + b"\n")
        stdout = io.BytesIO()
        self.assertEqual(M.serve(stdin, stdout), 0)
        return answers(stdout)

    def test_stdio_protocol_in_process(self):
        srv = D.DialogServer(self.root, 0)
        self.addCleanup(srv.close)
        threading.Thread(target=srv.serve, daemon=True).start()
        D.write_pointer(srv.url, self.root)
        lines = [rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}, 1),
                 rpc("notifications/initialized"),
                 rpc("tools/list", {}, 2),
                 tool("dialog_post", room="t002", **{"from": "Reviewer", "kind": "question", "to": "FO（vllm）", "text": "预期怎么推的"}),
                 tool("dialog_read", room="t002", since=0),
                 tool("dialog_wait", room="t002", since=1, seconds=1),
                 tool("dialog_rooms"),
                 rpc("no/such_method", {}, 9),
                 rpc("ping", {}, 3),
                 "这不是一个 JSON-RPC 请求"]
        got = self.run_proto(lines)
        by_id = {g.get("id"): g for g in got}
        self.assertEqual([g["id"] for g in got], [1, 2, "dialog_post", "dialog_read", "dialog_wait", "dialog_rooms", 9, 3, None])
        self.assertEqual((by_id[1]["result"]["protocolVersion"], by_id[1]["result"]["serverInfo"]["name"]), ("2025-03-26", "hongteng-dialog"))
        self.assertEqual(by_id[1]["result"]["capabilities"], {"tools": {}})
        self.assertEqual([t["name"] for t in by_id[2]["result"]["tools"]], ["dialog_post", "dialog_read", "dialog_wait", "dialog_rooms"])
        for t in by_id[2]["result"]["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object")
        self.assertEqual(payload(by_id["dialog_post"])["id"], 1)
        self.assertEqual(payload(by_id["dialog_read"])["messages"][0]["text"], "预期怎么推的")
        wait = payload(by_id["dialog_wait"])
        self.assertEqual((wait["messages"], wait["decided"]), ([], False))
        self.assertEqual(payload(by_id["dialog_rooms"])["rooms"][0]["room"], "t002")
        self.assertEqual((by_id[9]["error"]["code"], by_id[None]["error"]["code"]), (-32601, -32600))  # 方法不认识；请求不是对象
        self.assertEqual(by_id[3]["result"], {})

    def test_entry_point_as_a_real_subprocess(self):
        """按 MCP 配置里的写法起：python -I mcp_dialog.py，一行一条 JSON-RPC，stdout 只有响应。"""
        env = dict(os.environ, HONGTENG_DIALOG_POINTER=str(self.tmp / "pointer.json"), PYTHONUTF8="1")
        srv = D.DialogServer(self.root, 0)
        self.addCleanup(srv.close)
        threading.Thread(target=srv.serve, daemon=True).start()
        D.write_pointer(srv.url, self.root)
        got = self.run_proto([rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}, 1),
                              rpc("notifications/initialized"),
                              tool("dialog_post", room="t007", **{"from": "Strategist", "kind": "se_report", "text": "reports/SE整体分析_r1.md"}),
                              tool("dialog_read", room="t007")], env=env)
        self.assertEqual([g["id"] for g in got], [1, "dialog_post", "dialog_read"])
        self.assertEqual(payload(got[-1])["messages"][0]["text"], "reports/SE整体分析_r1.md")
        self.assertEqual(len(D.read_room(self.root, "t007")), 1)

    def test_without_a_server_the_tools_say_who_starts_it(self):
        got = self.run_proto([rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}}, 1),
                              tool("dialog_post", room="t002", **{"from": "Reviewer", "kind": "note", "text": "x"}),
                              tool("dialog_rooms")])
        for g in got[1:]:
            self.assertTrue(g["result"]["isError"])
            self.assertIn("cli.py dialog --project", json.loads(g["result"]["content"][0]["text"])["error"])
        with self.assertRaises(D.DialogError):
            M.call("dialog_nothing", {})
        self.assertEqual(M.handle(rpc("ping", {}, 5)), {})


class DialogCliTest(DialogCase):
    def test_cli_dialog_starts_serves_and_stops(self):
        env = dict(os.environ, HONGTENG_DIALOG_POINTER=str(self.tmp / "pointer.json"), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(ENGINE / "cli.py"), "dialog", "--project", str(self.root)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            url = None
            for _ in range(100):
                ptr = D.read_pointer()
                if ptr.get("url") and D.health(ptr["url"]):
                    url = ptr["url"]
                    break
                time.sleep(0.1)
            self.assertTrue(url, "对话服务器没有起来")
            self.assertEqual(D.health(url)["project"], str(self.root.resolve()))
            D.request(url, "/post", {"room": "t001", "from": "Reviewer", "kind": "note", "text": "经命令行起的服务器"})
            self.assertEqual(len(D.read_room(self.root, "t001")), 1)
            self.assertFalse((self.root / "state.db").exists())  # 对话服务器不开注册表
            self.assertTrue(D.stop()["stopped"])
            out, _ = p.communicate(timeout=20)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 0)
        text, rows, dec, i = out.decode("utf-8"), [], json.JSONDecoder(), 0
        while i < len(text):  # 命令行输出的是缩进的 JSON，可能不止一个
            while i < len(text) and text[i].isspace():
                i += 1
            if i >= len(text):
                break
            obj, i = dec.raw_decode(text, i)
            rows.append(obj)
        self.assertEqual((rows[0]["listening"], rows[-1]["stopped"]), (True, True))

    def test_cli_dialog_stop_when_nothing_runs(self):
        env = dict(os.environ, HONGTENG_DIALOG_POINTER=str(self.tmp / "pointer.json"), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        p = subprocess.run([sys.executable, "-I", str(ENGINE / "cli.py"), "dialog", "--project", str(self.root), "--stop"],
                           capture_output=True, timeout=30, env=env)
        self.assertEqual(p.returncode, 0)
        self.assertIn(b'"stopped": false', p.stdout)


if __name__ == "__main__":
    unittest.main()
