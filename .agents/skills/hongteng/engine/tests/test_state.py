"""状态机：表里有的跳转才放行；守卫不过就拒绝；事件日志被改写、插入、删末尾都能查出来。"""
import tempfile
import unittest
from pathlib import Path

from engine import state
from engine import util
from engine.registry import GuardFailed, IllegalTransition, Registry, PROJECT_SCHEMA

STATUSES = ["queued", "leased", "running", "scored", "invalid", "archived", "closed", "planned", "prepared",
            "deferred", "rejected", "proposed", "admitted", "in_trial", "pending", "valid", "invalidated",
            "superseded", "needs_review", "replayed", "approved", "released_trial", "validated", "revoked", "unknown"]


def insert(reg, table, key, obj_id, kind=None, status=""):
    if kind is None:
        reg.run("INSERT INTO %s(%s, status) VALUES(?,?)" % (table, key), obj_id, status)
    else:
        reg.run("INSERT INTO %s(%s, kind, status) VALUES(?,?,?)" % (table, key), obj_id, kind, status)


class TransitionTableTest(unittest.TestCase):
    def registry(self, schema=PROJECT_SCHEMA):
        util.set_head_dir(None)  # 内存库不记末条，不碰用户目录
        reg = Registry(":memory:", schema)
        self.addCleanup(reg.close)
        return reg

    def row_status(self, reg, table, key, obj_id):
        return reg.one("SELECT status FROM %s WHERE %s=?" % (table, key), obj_id)["status"]

    def test_every_illegal_trial_transition_is_rejected(self):
        for kind, table in state.TRIAL_TRANSITIONS.items():
            reg = self.registry()
            for cur in STATUSES:
                for new in STATUSES:
                    if cur not in table and new not in table:
                        continue
                    obj = "t-%s-%s-%s" % (kind, cur, new)
                    insert(reg, "trials", "trial_id", obj, kind, cur)
                    legal = new in table.get(cur, ())
                    if legal:
                        reg.transition("trials", "trial_id", obj, new, state.transitions_for({"kind": kind}))
                    else:
                        with self.assertRaises(IllegalTransition, msg="%s：%s → %s" % (kind, cur, new)):
                            reg.transition("trials", "trial_id", obj, new, state.transitions_for({"kind": kind}))
                    self.assertEqual(self.row_status(reg, "trials", "trial_id", obj), new if legal else cur)

    def test_candidate_table_transitions(self):
        cases = (("candidates", "candidate_id", state.CANDIDATE_TRANSITIONS, PROJECT_SCHEMA),)
        for table, key, allowed, schema in cases:
            reg = self.registry(schema)
            for cur in STATUSES:
                for new in STATUSES:
                    if cur not in allowed and new not in allowed:
                        continue
                    obj = "%s-%s-%s" % (table, cur, new)
                    insert(reg, table, key, obj, status=cur)
                    legal = new in allowed.get(cur, ())
                    if legal:
                        reg.transition(table, key, obj, new, allowed)
                    else:
                        with self.assertRaises(IllegalTransition, msg="%s：%s → %s" % (table, cur, new)):
                            reg.transition(table, key, obj, new, allowed)
                    self.assertEqual(self.row_status(reg, table, key, obj), new if legal else cur)

    def test_file_store_statuses(self):
        """经验和提案存文件，状态机只留在 state.py 里做文档和校验依据。"""
        for table, allowed in (("experiences", state.EXPERIENCE_TRANSITIONS),
                               ("proposals", state.PROPOSAL_TRANSITIONS)):
            for cur, news in allowed.items():
                self.assertTrue(news, table)
                for new in news:
                    self.assertIn(new, STATUSES, "%s：%s → %s 不在状态清单里" % (table, cur, new))

    def test_terminal_states_have_no_way_out(self):
        for table in state.TRIAL_TRANSITIONS.values():
            for done in ("archived", "closed", "rejected"):
                self.assertFalse(table.get(done))
        for done in ("invalidated", "superseded"):
            self.assertFalse(state.EXPERIENCE_TRANSITIONS.get(done))
        for done in ("revoked", "validated"):
            self.assertFalse(state.PROPOSAL_TRANSITIONS.get(done))
        self.assertFalse(state.CANDIDATE_TRANSITIONS.get("rejected"))

    def test_missing_row_is_rejected(self):
        reg = self.registry()
        with self.assertRaises(IllegalTransition):
            reg.transition("trials", "trial_id", "nope", "planned", state.TRIAL_TRANSITIONS["normal"])

    def test_guard_blocks_and_leaves_state(self):
        reg = self.registry()
        insert(reg, "trials", "trial_id", "t1", "normal", "queued")
        with self.assertRaises(GuardFailed) as cm:
            reg.transition("trials", "trial_id", "t1", "planned", state.TRIAL_TRANSITIONS["normal"],
                           guard=lambda r, row: ["卡还没冻结"])
        self.assertEqual(cm.exception.violations, ["卡还没冻结"])
        self.assertEqual(self.row_status(reg, "trials", "trial_id", "t1"), "queued")
        reg.transition("trials", "trial_id", "t1", "planned", state.TRIAL_TRANSITIONS["normal"],
                       guard=lambda r, row: [])
        self.assertEqual([r["kind"] for r in reg.all("SELECT kind FROM events")], ["transition"])
        ev = reg.one("SELECT detail FROM events")
        self.assertIn('"to":"planned"', ev["detail"].replace(" ", ""))


class ChainTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        util.set_head_dir(Path(self.dir.name) / "heads")
        self.addCleanup(util.set_head_dir, None)
        self.reg = Registry(Path(self.dir.name) / "r.db")
        self.addCleanup(self.reg.close)  # 先关连接再删目录，否则 Windows 下文件被占用
        for i in range(5):
            self.reg.log("engine", "step%d" % i, "t1", {"i": i})

    def test_clean_chain_verifies(self):
        self.assertEqual(self.reg.verify_chain(), [])
        self.assertTrue(self.reg.head_ok())

    def test_edit_is_detected(self):
        self.reg.run("UPDATE events SET actor='human:mallory' WHERE seq=3")
        self.assertEqual(self.reg.verify_chain(), [3])
        self.assertTrue(self.reg.head_ok())  # 改写中间一条由链查出；末条记录只管末尾

    def test_insertion_is_detected(self):
        r = self.reg.one("SELECT * FROM events WHERE seq=4")
        self.reg.run("INSERT INTO events(seq, at, actor, kind, ref, detail, prev, hash) VALUES(?,?,?,?,?,?,?,?)",
                     99, r["at"], "engine", "forged", "t1", '{"x":1}', r["hash"], "0" * 64)
        self.assertEqual(self.reg.verify_chain(), [99])

    def test_tail_removal_is_detected(self):
        """删掉日志末尾的一段：链本身还是连着的，靠项目外记的末条记录查出来。"""
        self.reg.run("DELETE FROM events WHERE seq>3")
        self.assertEqual(self.reg.verify_chain(), [])
        self.assertFalse(self.reg.head_ok())

    def test_whole_log_removal_is_detected(self):
        self.reg.run("DELETE FROM events")
        self.assertEqual(self.reg.verify_chain(), [])
        self.assertFalse(self.reg.head_ok())

    def test_rehash_without_key_is_detected(self):
        """改了记录再把哈希重算一遍：没有密钥算不出正确的链。"""
        r = self.reg.one("SELECT * FROM events WHERE seq=3")
        body = util.canonical({"at": r["at"], "actor": "engine", "kind": "forged", "ref": r["ref"], "detail": None})
        fake = util.sha256_bytes((r["prev"] + body).encode("utf-8"))
        self.reg.run("UPDATE events SET kind='forged', detail=NULL, hash=? WHERE seq=3", fake)
        self.assertEqual(self.reg.verify_chain(), [3, 4])  # 第 3 条起链就断了

    def test_unwritable_head_dir_is_reported_not_hidden(self):
        """末条记录写不出去时不假装记上了：head_tracked 为 False，由调用方如实报出。"""
        util.set_head_dir(Path(self.dir.name) / "file-not-dir" / "heads")
        Path(self.dir.name, "file-not-dir").write_text("x", encoding="utf-8")
        self.reg.log("engine", "one-more", None, {})
        self.assertFalse(self.reg.head_tracked)


if __name__ == "__main__":
    unittest.main()
