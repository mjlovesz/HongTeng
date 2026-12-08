"""密封库。全量精度集、中集、真实 shape 任务的题面和答案只登记哈希，不进项目目录。

agent 拿不到题面：评测由本模块直接请求被测服务，只返回分数。每次查询计数，超过预算拒绝。
载荷放在 tasks/vault/ 下（不进 git），路径是组织上的隔离，不是操作系统级的隔离：
同一台机器上的进程技术上能读到这个目录。
"""
import concurrent.futures
import json
import re
import urllib.request
from pathlib import Path

from engine import util
from engine import yamllite

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS payloads(name TEXT PRIMARY KEY, sha256 TEXT, kind TEXT, n INTEGER,"
    " params TEXT, path TEXT, sealed_at TEXT, sealed_by TEXT)",
    "CREATE TABLE IF NOT EXISTS queries(query_id TEXT PRIMARY KEY, project TEXT, trial_id TEXT,"
    " payload TEXT, correct INTEGER, n INTEGER, score REAL, at TEXT)",
]


class VaultError(Exception):
    pass


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text)).rstrip("。.")


def extract_answer(text: str, pattern):
    if not pattern:
        return _norm(text)
    ms = re.findall(pattern, text)
    return ms[-1].strip().rstrip(".").rstrip("0").rstrip(".") if ms else ""


def score_items(items, responses, pattern) -> int:
    correct = 0
    for item, resp in zip(items, responses):
        want, got = item.get("answer"), resp
        if pattern:
            want, got = extract_answer(str(want), pattern), extract_answer(str(resp), pattern)
        else:  # 不配正则：去掉空白后整段比较，答案写成数字也行
            want, got = _norm(want), _norm(got)
        if got == want:
            correct += 1
    return correct


class Vault:
    def __init__(self, tasks_root):
        self.dir = Path(tasks_root) / "vault"
        (self.dir / "payloads").mkdir(parents=True, exist_ok=True)
        self.db = util.sqlite_connect(self.dir / "vault.db", SCHEMA)

    def close(self):
        self.db.close()

    def payload(self, name):
        row = self.db.execute("SELECT * FROM payloads WHERE name=?", (name,)).fetchone()
        if not row:
            raise VaultError("载荷没有登记：%s" % name)
        return row

    def seal(self, name, file, sealed_by) -> dict:
        path = Path(file)
        obj = yamllite.load_file(path)
        if not isinstance(obj, dict) or not isinstance(obj.get("items"), list) or not obj["items"]:
            raise VaultError("载荷要是有非空 items 列表的映射")
        for it in obj["items"]:
            if not isinstance(it, dict) or "prompt" not in it or "answer" not in it:
                raise VaultError("每道题要有 prompt 和 answer")
        if obj.get("kind", "eval") != "eval":
            raise VaultError("现在只支持 kind: eval")
        dst = self.dir / "payloads" / (name + ".json")
        dst.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        sha = util.sha256_file(dst)
        self.db.execute("INSERT INTO payloads(name, sha256, kind, n, params, path, sealed_at, sealed_by)"
                         " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET sha256=excluded.sha256,"
                         " n=excluded.n, params=excluded.params, path=excluded.path, sealed_at=excluded.sealed_at",
                         (name, sha, obj.get("kind", "eval"), len(obj["items"]),
                          json.dumps(obj.get("params", {}), ensure_ascii=False), str(dst), util.now(), sealed_by))
        self.db.commit()
        return {"name": name, "sha256": sha, "n": len(obj["items"])}

    def seal_record(self, name) -> dict:
        row = self.payload(name)
        return {"name": name, "sha256": row["sha256"], "n": row["n"]}

    def remaining(self, project, trial_id, payload, budget) -> int:
        used = self.db.execute("SELECT COUNT(*) AS c FROM queries WHERE project=? AND trial_id=? AND payload=?",
                               (project, trial_id, payload)).fetchone()["c"]
        return budget - used

    def evaluate(self, ctx, trial_id, payload_name, endpoint) -> dict:
        row = self.payload(payload_name)
        if util.sha256_file(row["path"]) != row["sha256"]:
            raise VaultError("载荷文件和登记哈希不一致：%s" % payload_name)
        budget = ctx.contract.get("vault_budget", {}).get(payload_name, 1)
        project = ctx.root.name
        left = self.remaining(project, trial_id, payload_name, budget)
        if left <= 0:
            raise VaultError("载荷 %s 对这次试次的查询预算已用完（上限 %d），同一候选不许重复查询" % (payload_name, budget))
        obj = json.loads(Path(row["path"]).read_text(encoding="utf-8"))
        responses = self._ask(endpoint, obj, [it["prompt"] for it in obj["items"]])
        pattern = obj.get("params", {}).get("answer_regex")
        correct = score_items(obj["items"], responses, pattern)
        n = len(obj["items"])
        qid = "q%03d" % (self.db.execute("SELECT COALESCE(MAX(rowid), 0) AS m FROM queries").fetchone()["m"] + 1)
        self.db.execute("INSERT INTO queries(query_id, project, trial_id, payload, correct, n, score, at)"
                         " VALUES(?,?,?,?,?,?,?,?)",
                         (qid, project, trial_id, payload_name, correct, n, correct / n, util.now()))
        self.db.commit()
        ctx.reg.run("INSERT INTO vault_refs(query_id, trial_id, payload, score, correct, n, at) VALUES(?,?,?,?,?,?,?)"
                    " ON CONFLICT(query_id) DO UPDATE SET trial_id=excluded.trial_id, payload=excluded.payload",
                    qid, trial_id, payload_name, correct / n, correct, n, util.now())
        ctx.reg.log("vault", "vault_query", trial_id, {"query_id": qid, "payload": payload_name, "correct": correct, "n": n})
        return {"query_id": qid, "payload": payload_name, "correct": correct, "n": n, "score": correct / n,
                "remaining_budget": left - 1}

    def _ask(self, endpoint, obj, prompts):
        params = obj.get("params", {})
        messages = ([{"role": "system", "content": params["system"]}] if params.get("system") else [])
        body_base = {"model": params.get("model", "default"), "temperature": 0,
                     "max_tokens": params.get("max_tokens", 512)}
        workers = int(params.get("concurrency", 8))

        def one(prompt):
            body = dict(body_base, messages=messages + [{"role": "user", "content": prompt}])
            req = urllib.request.Request(endpoint, data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=float(params.get("timeout_s", 120))) as r:
                out = json.loads(r.read().decode("utf-8"))
            if "choices" in out:
                ch = out["choices"][0]
                return (ch.get("message") or {}).get("content", ch.get("text", ""))
            return out.get("text", "")

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            return list(ex.map(one, prompts))
