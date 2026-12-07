"""注册表。一个项目一个 sqlite 库，跨项目的经验库和发布表共用一个库。

受保护区的表只有引擎经合法跳转才能写。事件日志带链式哈希：每条记录引用前一条的哈希，
verify 能查出被改写、插入或删除的记录。
"""
import json
import sqlite3
from pathlib import Path

from engine import util


class RegistryError(Exception):
    pass


class IllegalTransition(RegistryError):
    def __init__(self, violations):
        super().__init__("；".join(violations))
        self.violations = list(violations)


class GuardFailed(IllegalTransition):
    pass


def jload(s):
    if s is None or s == "":
        return None
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return s


def jdump(o) -> str:
    return None if o is None else json.dumps(o, ensure_ascii=False)


PROJECT_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT,"
    " kind TEXT, ref TEXT, detail TEXT, prev TEXT, hash TEXT)",
    "CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, n INTEGER)",
    "CREATE TABLE IF NOT EXISTS candidates(candidate_id TEXT PRIMARY KEY, generator TEXT, title TEXT,"
    " mechanism_key TEXT, params_key TEXT, assumption_keys TEXT, expected TEXT, confidence REAL,"
    " cost_tier TEXT, changes TEXT, numerics_changed INTEGER, risk TEXT, budget_npu_minutes REAL,"
    " evidence TEXT, status TEXT, body TEXT, reject_reason TEXT, created_at TEXT)",
    "CREATE TABLE IF NOT EXISTS falsified(assumption_key TEXT PRIMARY KEY, evidence_trial TEXT,"
    " scope TEXT, note TEXT, at TEXT)",
    "CREATE TABLE IF NOT EXISTS trials(trial_id TEXT PRIMARY KEY, kind TEXT, candidate_id TEXT,"
    " generator TEXT, status TEXT, title TEXT, card_sha256 TEXT, card TEXT, review TEXT, revisions INTEGER,"
    " code_commit TEXT, patch_sha256 TEXT, allowlist TEXT, numerics_changed INTEGER,"
    " cited_experiences TEXT, created_at TEXT, close_reason TEXT, artifacts TEXT)",
    "CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, trial_id TEXT, lease_id TEXT, slot_id TEXT,"
    " cards INTEGER, container TEXT, start TEXT, end TEXT, npu_minutes REAL, harness_before TEXT,"
    " harness_after TEXT, steps TEXT, numerics_eval TEXT, accuracy TEXT, body TEXT, attempt INTEGER)",
    "CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
    " trial_id TEXT, scope TEXT, role TEXT, metric TEXT, round INTEGER, value REAL, included INTEGER,"
    " raw_path TEXT, raw_sha256 TEXT)",
    "CREATE TABLE IF NOT EXISTS scores(trial_id TEXT, run_id TEXT, scope TEXT, metric TEXT,"
    " median REAL, lo REAL, hi REAL, vs_champion REAL, gain REAL, calib REAL, in_expected INTEGER,"
    " confirmed INTEGER, regressed INTEGER)",
    "CREATE TABLE IF NOT EXISTS gate_results(trial_id TEXT, run_id TEXT, gate TEXT, ok INTEGER, detail TEXT)",
    "CREATE TABLE IF NOT EXISTS eligibility(trial_id TEXT, run_id TEXT, eligible INTEGER, reasons TEXT,"
    " acceptance TEXT, sla TEXT)",
    "CREATE TABLE IF NOT EXISTS verdicts(trial_id TEXT PRIMARY KEY, value TEXT, attribution TEXT,"
    " narrative TEXT, evidence TEXT, adopt INTEGER, experiences TEXT, repeated_pitfalls TEXT,"
    " reviewed_by TEXT, reviewed_at TEXT)",
    "CREATE TABLE IF NOT EXISTS adopted(trial_id TEXT PRIMARY KEY, adopted_at TEXT)",
    "CREATE TABLE IF NOT EXISTS champion(id INTEGER PRIMARY KEY AUTOINCREMENT, version INTEGER,"
    " baseline_trial TEXT, trial_ids TEXT, run_id TEXT, score_key TEXT, note TEXT, set_by TEXT, set_at TEXT)",
    "CREATE TABLE IF NOT EXISTS experiences(experience_id TEXT PRIMARY KEY, kind TEXT, statement TEXT,"
    " trigger TEXT, scope TEXT, evidence TEXT, status TEXT, supersedes TEXT, depends_on TEXT, stats TEXT,"
    " origin TEXT, created_at TEXT, reviewed_by TEXT, note TEXT)",
    "CREATE TABLE IF NOT EXISTS experiences_cites(trial_id TEXT, experience_id TEXT, outcome TEXT,"
    " at TEXT)",
    "CREATE TABLE IF NOT EXISTS leases(lease_id TEXT PRIMARY KEY, trial_id TEXT, slot_id TEXT, status TEXT,"
    " granted_at TEXT, released_at TEXT, approved_minutes REAL, npu_minutes REAL, hostprof INTEGER,"
    " harness TEXT)",
    "CREATE TABLE IF NOT EXISTS budget(id INTEGER PRIMARY KEY AUTOINCREMENT, delta INTEGER, reason TEXT,"
    " actor TEXT, at TEXT)",
    "CREATE TABLE IF NOT EXISTS tasks(task_id TEXT PRIMARY KEY, kind TEXT, ref TEXT, spec TEXT,"
    " status TEXT, attempts INTEGER, result TEXT, issued_at TEXT, done_at TEXT)",
    "CREATE TABLE IF NOT EXISTS finals(id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT, plan TEXT,"
    " review TEXT, run_id TEXT, revisions INTEGER, result TEXT, created_at TEXT)",
    "CREATE TABLE IF NOT EXISTS audits(id INTEGER PRIMARY KEY AUTOINCREMENT, harness_sha256 TEXT,"
    " passed INTEGER, failures TEXT, at TEXT, actor TEXT)",
    "CREATE TABLE IF NOT EXISTS vault_refs(query_id TEXT PRIMARY KEY, trial_id TEXT, payload TEXT,"
    " score REAL, correct INTEGER, n INTEGER, at TEXT)",
    "CREATE TABLE IF NOT EXISTS transmits(seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE,"
    " at TEXT, time_note TEXT, from_who TEXT, to_who TEXT, channel TEXT, purpose TEXT, payload TEXT,"
    " result TEXT, artifact TEXT, stage TEXT, task_id TEXT, actor TEXT, recorded_at TEXT)",
    "CREATE TABLE IF NOT EXISTS harness_waivers(lease_id TEXT PRIMARY KEY, trial_id TEXT, reason TEXT,"
    " actor TEXT, at TEXT)",
]

LIBRARY_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT,"
    " kind TEXT, ref TEXT, detail TEXT, prev TEXT, hash TEXT)",
    "CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, n INTEGER)",
    "CREATE TABLE IF NOT EXISTS experiences(experience_id TEXT PRIMARY KEY, kind TEXT, statement TEXT,"
    " trigger TEXT, scope TEXT, evidence TEXT, status TEXT, supersedes TEXT, depends_on TEXT, stats TEXT,"
    " origin TEXT, created_at TEXT, reviewed_by TEXT, note TEXT)",
    "CREATE TABLE IF NOT EXISTS proposals(proposal_id TEXT PRIMARY KEY, project TEXT, layer TEXT,"
    " target TEXT, change TEXT, diff TEXT, claim TEXT, evidence TEXT, status TEXT, replay TEXT,"
    " transfer TEXT, approved_by TEXT, version TEXT, created_at TEXT, note TEXT)",
    "CREATE TABLE IF NOT EXISTS skill_use(project TEXT PRIMARY KEY, release_version TEXT, at TEXT)",
]


class Registry:
    def __init__(self, path, schema=PROJECT_SCHEMA):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.row_factory = sqlite3.Row
        self.head_tracked = True
        for s in schema:
            self.db.execute(s)
        self.db.commit()

    def close(self):
        self.db.close()

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def run(self, sql, *args):
        cur = self.db.execute(sql, args)
        self.db.commit()
        return cur

    # ---- meta 与编号 ----
    def meta_get(self, key, default=None):
        row = self.one("SELECT value FROM meta WHERE key=?", key)
        return jload(row["value"]) if row else default

    def meta_set(self, key, value):
        self.run("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, jdump(value))

    def next_id(self, prefix: str) -> str:
        name = "id_" + prefix
        self.run("INSERT INTO counters(name, n) VALUES(?, 1) ON CONFLICT(name) DO UPDATE SET n=n+1", name)
        return "%s%03d" % (prefix, self.one("SELECT n FROM counters WHERE name=?", name)["n"])

    # ---- 事件日志 ----
    def log(self, actor, kind, ref, detail):
        row = self.one("SELECT hash FROM events ORDER BY seq DESC LIMIT 1")
        prev = row["hash"] if row else "GENESIS"
        at = util.now()
        body = util.canonical({"at": at, "actor": actor, "kind": kind, "ref": ref, "detail": detail})
        h = util.chain_mac(prev, body)
        cur = self.run("INSERT INTO events(at, actor, kind, ref, detail, prev, hash) VALUES(?,?,?,?,?,?,?)",
                       at, actor, kind, ref, jdump(detail), prev, h)
        self._write_head(cur.lastrowid, h)
        return cur.lastrowid

    def _write_head(self, seq, h):
        """末条记录写到项目目录之外：删掉日志末尾的一段，这里对不上。写不了（目录不可写）就不记，verify 里如实报。"""
        self.head_tracked = False
        p = util.head_file(self.path)
        if p is None:
            self.head_tracked = True
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("%d %s" % (seq, h), encoding="utf-8")
            self.head_tracked = True
        except OSError:
            self.head_tracked = False

    def head_ok(self) -> bool:
        """末条记录和项目外记的一致。没有外部记录（从没写成功过）也算不一致。"""
        p = util.head_file(self.path)
        if p is None:
            return True
        try:
            seq, h = p.read_text(encoding="utf-8").split()
        except (OSError, ValueError):
            return False
        row = self.one("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1")
        return bool(row) and str(row["seq"]) == seq and row["hash"] == h

    def verify_chain(self):
        """返回对不上的记录号。空列表表示日志本身完整；末尾被删要看 head_ok()。"""
        bad, prev = [], "GENESIS"
        for r in self.all("SELECT * FROM events ORDER BY seq"):
            body = util.canonical({"at": r["at"], "actor": r["actor"], "kind": r["kind"],
                                   "ref": r["ref"], "detail": jload(r["detail"])})
            if r["prev"] != prev or r["hash"] != util.chain_mac(prev, body):
                bad.append(r["seq"])
            prev = r["hash"]
        return bad

    # ---- 状态跳转 ----
    def transition(self, table, key, obj_id, new, allowed, actor="engine", detail=None, guard=None):
        row = self.one("SELECT * FROM %s WHERE %s=?" % (table, key), obj_id)
        if row is None:
            raise IllegalTransition(["%s 里没有 %s" % (table, obj_id)])
        cur = row["status"]
        if new not in allowed.get(cur, ()):
            raise IllegalTransition(["%s %s：%s → %s 不是合法跳转" % (table, obj_id, cur, new)])
        errors = list(guard(self, row) or []) if guard else []
        if errors:
            raise GuardFailed(errors)
        self.run("UPDATE %s SET status=? WHERE %s=?" % (table, key), new, obj_id)
        self.log(actor, "transition", obj_id, {"table": table, "from": cur, "to": new, "detail": detail})
