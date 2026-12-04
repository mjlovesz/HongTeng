"""样例项目回放：手写报告回放进引擎，对账必须通过；对账本身要能发现对不上的数。"""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from engine import replay_sample as R


class ReplaySampleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.sample = Path(__file__).resolve().parents[5] / "examples" / "sample-project"
        cls.report = R.replay(cls.sample, Path(cls.dir.name) / "replay")
        cls.bad = R.reconcile(cls.report)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_sample_project_is_there(self):
        self.assertTrue((self.sample / "exps" / "exp-base" / "RESULT.md").is_file())

    def test_every_point_matches_recomputation(self):
        self.assertEqual(self.bad, [])

    def test_engine_scores_the_sample_numbers(self):
        b = self.report["exp-base"]
        self.assertAlmostEqual(b["engine"][8]["ttft_ms"]["median"], 334.9)
        self.assertAlmostEqual(b["engine"][8]["ttft_ms"]["lo"], 333.4)
        self.assertAlmostEqual(b["engine"][8]["ttft_ms"]["hi"], 336.5)
        self.assertAlmostEqual(b["engine"][1]["ttft_ms"]["median"], 146.1)
        self.assertEqual(b["work_point"], 8)
        e1, e2 = self.report["exp1_20261202_cudagraph"], self.report["exp2_20261202_gdn_fused"]
        self.assertAlmostEqual(e1["engine"][8]["ttft_ms"]["median"], 322.05)
        self.assertAlmostEqual(e2["engine"][8]["ttft_ms"]["median"], 311.15)
        self.assertAlmostEqual(e2["engine"][16]["ttft_ms"]["median"], 584.0)  # 只有汇总值的点，按同值回放

    def test_conclusions_match_the_report(self):
        e1, e2 = self.report["exp1_20261202_cudagraph"], self.report["exp2_20261202_gdn_fused"]
        self.assertEqual((e1["out_of_range"], e1["attribution"], e1["expected"]), (["ttft_ms"], "theory", [305.0, 315.0]))
        self.assertEqual((e2["out_of_range"], e2["attribution"]), ([], "consistent"))
        self.assertTrue(e1["eligible"] and e2["eligible"])
        self.assertEqual(self.report["_adopted"], ["t002", "t003"])
        self.assertEqual(self.report["_falsified"], ["图前准备的主机下发会被图捕获吸收。"])
        self.assertTrue(any(k.startswith("x") and "图前准备" in v for k, v in self.report["_experiences"].items()))

    def test_headline_is_mean_and_differs_from_median(self):
        """报告头部是去首轮取均值；exp2 的逐轮值分散，均值和中位数差 2 ms 多，列出来但不作判定。"""
        e2 = self.report["exp2_20261202_gdn_fused"]
        self.assertAlmostEqual(e2["head"]["ttft_ms"] - e2["engine"][8]["ttft_ms"]["median"], 2.55)

    def test_reconcile_catches_tampering(self):
        import copy
        r = copy.deepcopy(self.report)
        r["exp-base"]["engine"][8]["ttft_ms"]["median"] += 0.5
        r["exp2_20261202_gdn_fused"]["out_of_range"] = ["ttft_ms"]
        r["_adopted"] = []
        bad = R.reconcile(r)
        self.assertEqual(len(bad), 3, bad)
        self.assertTrue(any("基线 c8 ttft_ms" in x for x in bad))

    def test_parser_details(self):
        text = (self.sample / "exps" / "exp-base" / "RESULT.md").read_text(encoding="utf-8")
        self.assertEqual(R.front_matter(text)["指标"]["ttft_ms"], 334.9)
        self.assertEqual(R.front_matter(text)["机时"], 150)
        rounds = R.rounds_table(text)
        self.assertEqual((len(rounds[8]), len(rounds[1])), (5, 5))
        self.assertAlmostEqual(rounds[8][1]["qps_total"], 0.77)
        self.assertEqual(rounds[1][1]["qps_total"], None)
        pts = R.points_table(text)
        self.assertEqual((pts[16]["n"], pts[8]["qps_per_card"]), (5, 0.188))
        exp1 = (self.sample / "exps" / "exp1_20261202_cudagraph")
        cd = R.card_from((exp1 / "EXP.md").read_text(encoding="utf-8"), "exp1_20261202_cudagraph")
        self.assertEqual((cd["expected"]["ttft_ms"]["range"], cd["expected"]["ttft_ms"]["upper"], cd["reviewed"], cd["types"]),
                         ([305.0, 315.0], 301.0, True, ["params"]))
        self.assertEqual(cd["acceptance"][0], {"metric": "ttft_ms", "op": "lt", "value": 333.0})
        entries = R.experience_entries((self.sample / "EXPERIENCE.md").read_text(encoding="utf-8"))
        self.assertEqual(entries["E-002"]["status"], "有效")
        self.assertTrue(entries["E-003"]["statement"].startswith("估图模式的收益前"))

    def test_refuses_to_reuse_a_directory(self):
        with self.assertRaises(SystemExit):
            R.replay(self.sample, Path(self.dir.name) / "replay")

    def test_main_exit_code_and_output(self):
        import shutil
        out = Path(self.dir.name) / "cli"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = R.main(["--sample", str(self.sample), "--out", str(out)])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("对账通过", buf.getvalue())
        self.assertIn("311.15", buf.getvalue())  # 报告头和引擎的差如实列出
        shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
