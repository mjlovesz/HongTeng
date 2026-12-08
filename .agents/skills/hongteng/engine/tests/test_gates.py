"""门禁的读取部分和评分里的判定函数：只读原始文件，样本数不对、哈希不对一律拒绝。"""
import json
import unittest

from engine import fixtures as F
from engine import gates, scorer, util


def raw_file(tmp, obj):
    p = tmp / "r1.json"
    p.write_text(json.dumps(obj), encoding="utf-8")
    return {"file": "r1.json", "sha256": util.sha256_file(p)}


class ReadRoundTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        from pathlib import Path
        self.tmp = Path(self.dir.name)

    def read(self, raw, adapter="raw_per_request", cards=4, sign=True, **rec):
        rec_ = raw_file(self.tmp, raw)
        if not sign:
            rec_["sha256"] = "0" * 64
        rec_.update(rec)
        return gates.read_round(self.tmp, rec_, cards, adapter)

    def test_valid_raw_round(self):
        r = self.read(F.raw_dict(n=10))
        self.assertEqual(r["requests"], 10)
        self.assertAlmostEqual(r["metrics"]["ttft_ms"], util.median(F.raw_dict(n=10)["ttft_ms"]))
        self.assertAlmostEqual(r["metrics"]["qps_per_card"], 10 / F.raw_dict(n=10)["duration_s"] / 4)
        self.assertIn("input_len", r)

    def test_errors_shorten_tpot(self):
        raw = F.raw_dict(n=10)
        raw["errors"] = 2
        raw["tpot_ms"] = raw["tpot_ms"][:8]
        r = self.read(raw)
        self.assertEqual(len(raw["tpot_ms"]), 8)
        self.assertAlmostEqual(r["metrics"]["tpot_ms"], util.median(raw["tpot_ms"]))

    def test_missing_samples_rejected(self):
        raw = F.raw_dict(n=10)
        raw["ttft_ms"] = raw["ttft_ms"][:9]
        with self.assertRaisesRegex(gates.RawError, "样本数 9 != 发出请求数 10"):
            self.read(raw)
        raw = F.raw_dict(n=10)
        raw["tpot_ms"] = raw["tpot_ms"][:9]
        with self.assertRaisesRegex(gates.RawError, "TPOT 样本数"):
            self.read(raw)

    def test_missing_keys_hash_and_unknown_adapter(self):
        raw = F.raw_dict()
        raw.pop("hits")
        with self.assertRaisesRegex(gates.RawError, "缺字段 hits"):
            self.read(raw)
        with self.assertRaisesRegex(gates.RawError, "哈希不一致"):
            self.read(F.raw_dict(), sign=False)
        with self.assertRaisesRegex(gates.RawError, "未知的适配器"):
            self.read(F.raw_dict(), adapter="other")
        with self.assertRaisesRegex(gates.RawError, "原始文件不存在"):
            gates.read_round(self.tmp, {"file": "nope.json", "sha256": "0" * 64}, 4, "raw_per_request")
        self.tmp.joinpath("bad.json").write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(gates.RawError, "不是合法 JSON"):
            gates.read_round(self.tmp, {"file": "bad.json", "sha256": util.sha256_file(self.tmp / "bad.json")}, 4, "raw_per_request")

    def test_legacy_adapter_reads_reported_values(self):
        r = self.read({"requests": 60, "errors": 0, "input_len": 11500, "hits": 1, "queries": 1,
                       "metrics": {"ttft_ms": 334.9, "tpot_ms": 11.41}}, adapter="legacy_metrics")
        self.assertEqual(r["metrics"]["ttft_ms"], 334.9)
        with self.assertRaisesRegex(gates.RawError, "缺 metrics"):
            self.read({"requests": 60}, adapter="legacy_metrics")


class StepOrderTest(unittest.TestCase):
    OK = [{"name": n, "ok": True} for n in ["check_env", "warmup", "correctness", "small_set", "formal", "sweep", "prof", "cleanup"]]

    def steps(self, names, ok=True):
        return {"steps": [{"name": n, "ok": ok} for n in names]}

    def test_full_order_passes(self):
        self.assertEqual(gates.step_errors({"steps": self.OK}), [])

    def test_missing_wrong_order_failed_unknown(self):
        self.assertEqual(gates.step_errors(self.steps([s["name"] for s in self.OK if s["name"] != "correctness"])), ["缺步骤 correctness"])
        e = gates.step_errors(self.steps(["check_env", "warmup", "formal", "correctness", "sweep", "cleanup"]))
        self.assertEqual(e, ["步骤 formal 顺序不对"])
        self.assertEqual(gates.step_errors(self.steps(["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"], ok=False)),
                         ["步骤 check_env 没有成功", "步骤 warmup 没有成功", "步骤 correctness 没有成功", "步骤 formal 没有成功",
                          "步骤 sweep 没有成功", "步骤 cleanup 没有成功"])
        self.assertEqual(gates.step_errors(self.steps(["check_env", "warmup", "correctness", "formal", "sweep", "tune", "cleanup"])),
                         ["未知步骤 tune"])
        self.assertEqual(gates.step_errors({"steps": []}), ["没有记录运行步骤"])
        self.assertEqual(gates.step_errors({}), ["没有记录运行步骤"])


class CriterionTest(unittest.TestCase):
    med, base = {"ttft_ms": 310.0, "tpot_ms": 11.2}, {"tpot_ms": 11.41}

    def test_ops(self):
        self.assertTrue(scorer.eval_criterion({"metric": "ttft_ms", "op": "lt", "value": 320}, self.med, self.base)[0])
        self.assertFalse(scorer.eval_criterion({"metric": "ttft_ms", "op": "lt", "value": 300}, self.med, self.base)[0])
        self.assertTrue(scorer.eval_criterion({"metric": "ttft_ms", "op": "between", "range": [305, 315]}, self.med, self.base)[0])
        self.assertTrue(scorer.eval_criterion({"metric": "tpot_ms", "op": "within_pct", "value": 5}, self.med, self.base)[0])
        self.assertFalse(scorer.eval_criterion({"metric": "tpot_ms", "op": "within_pct", "value": 1}, self.med, self.base)[0])
        self.assertFalse(scorer.eval_criterion({"metric": "qps_per_card", "op": "ge", "value": 1}, self.med, self.base)[0])
        self.assertFalse(scorer.eval_criterion({"metric": "ttft_ms", "op": "like", "value": 1}, self.med, self.base)[0])
        self.assertFalse(scorer.eval_criterion({"metric": "ttft_ms", "op": "between", "range": [315, 305]}, self.med, self.base)[0])


class MiscTest(unittest.TestCase):
    def test_median_and_time(self):
        self.assertEqual(util.median([3, 1, 2]), 2)
        self.assertEqual(util.median([4, 1, 3, 2]), 2.5)
        with self.assertRaises(ValueError):
            util.median([])
        self.assertAlmostEqual(util.minutes_between("2026-12-04T10:00:00+08:00", "2026-12-04T11:30:00+08:00"), 90)
        with self.assertRaises(ValueError):
            util.minutes_between("2026-12-04T10:00:00", "2026-12-04T11:30:00+08:00")

    def test_harness_hash_tracks_engine_files(self):
        import tempfile, shutil
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(Path(__file__).resolve().parents[1] / "util.py", d)
            h1 = util.harness_hash(d)
            self.assertEqual(h1, util.harness_hash(d))
            (Path(d) / "extra.py").write_text("x = 1\n", encoding="utf-8")
            self.assertNotEqual(h1, util.harness_hash(d))

    def test_ver_scope_and_extract(self):
        from engine.experience import _ver_ok, scope_matches
        self.assertTrue(_ver_ok(">= 8.0", "8.1.RC1"))
        self.assertFalse(_ver_ok(">= 8.0", "7.5"))
        self.assertTrue(_ver_ok("*", "anything"))
        self.assertTrue(scope_matches({"hardware": ["910C"], "cann": ">= 8.0"}, {"hardware": ["910C"], "cann": "8.0.RC1"}))
        self.assertFalse(scope_matches({"hardware": ["910B"]}, {"hardware": ["910C"]}, require=True))
        self.assertTrue(scope_matches({"hardware": ["910B"]}, {"hardware": ["910C"]}, require=False))
        from engine.vault import extract_answer, score_items
        self.assertEqual(extract_answer("答案是 42。", "-?\\d+"), "42")
        self.assertEqual(score_items([{"answer": 7}, {"answer": 8}], ["7", "x"], None), 1)


if __name__ == "__main__":
    unittest.main()
