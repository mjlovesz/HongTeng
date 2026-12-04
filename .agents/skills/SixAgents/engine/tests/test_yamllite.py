"""YAML 子集解析器：支持的要读对，不支持的要报错而不是猜。"""
import unittest

from engine import fixtures as F
from engine import util
from engine import yamllite as Y


class YamlLiteTest(unittest.TestCase):
    def test_block_mapping_and_sequences(self):
        doc = Y.loads("# 注释\na: 1\nb: [1, 2]\nc:\n  - x\n  - y: true\n    z: null\n  - k:\n      l: 1\nd: {}\ne: []\n")
        self.assertEqual(doc["c"][1], {"y": True, "z": None})
        self.assertEqual(doc["c"][2], {"k": {"l": 1}})
        self.assertEqual(doc, {"a": 1, "b": [1, 2], "c": ["x", {"y": True, "z": None}, {"k": {"l": 1}}], "d": {}, "e": []})

    def test_flow_and_multiline_json(self):
        self.assertEqual(Y.loads('{"a": [1,\n   2], "b": {"c": 3}}\n'), {"a": [1, 2], "b": {"c": 3}})
        self.assertEqual(Y.loads("a: {x: 1, y: [2, 3]}\n"), {"a": {"x": 1, "y": [2, 3]}})

    def test_scalars(self):
        doc = Y.loads("a: 'q: x'\nb: http://x/y\nc: 8.0\nd: -12\ne: 1.5e3\nf: \"双引号\"\ncann: >= 8.0\ng: False\n")
        self.assertEqual(doc, {"a": "q: x", "b": "http://x/y", "c": 8.0, "d": -12, "e": 1500.0, "f": "双引号",
                               "cann": ">= 8.0", "g": False})

    def test_unsupported_syntax_is_rejected(self):
        for bad in ("a: |\n  多行\n", "a: >\n  多行\n", "a: &anchor 1\n", "&a 1\nb: *a\n", "a: 1\n  b: 2\n",
                    "a: 1\na: 2\n", "a:\tb: 1\n", "c:\n  - y: true\n     z: 1\n", "a: [1,\n  2\nb: 3\n"):
            with self.assertRaises(Y.YamlError, msg=bad):
                Y.loads(bad)

    def test_handwritten_contract_matches_fixture(self):
        """人手写的 YAML 契约和测试夹具里的字典读出来要一样。"""
        text = """contract_id: demo
version: 1
approved_by: human
goal:
  primary: ttft_ms
  sla: {tpot_ms: 11.5, ttft_ms: 450}
  targets: {ttft_ms: 300}
metrics:
  ttft_ms: {direction: lower}
  tpot_ms: {direction: lower}
  qps_per_card: {direction: higher}
  throughput_tok_s: {direction: higher}
workload:
  input_len: 11500
  output_len: 200
  hit_rate_window: [0.37, 0.43]
  concurrency_points: [1, 4, 8, 16, 32]
  cards: 4
  warmup_requests: 64
  repeats_formal: 5
boundary: {params: true, code: true, operators: true, quant: true, speculative: true}
accuracy:
  small_set: {name: gsm8k_50, max_drop_items: 1}
  mid_set: mid_v1
  full_set: full_v1
gates: {error_rate_max: 0.0, repeats_min: 3}
sealed_payloads: [full_v1, mid_v1]
adapter: raw_per_request
budget: {npu_minutes: 720, wall_clock_hours: 24}
stop: {no_gain_trials: 3, empty_rounds: 2}
autonomy:
  level: supervised
  mandatory_stops: [contract, skill_release, budget_increase, contract_change]
authorized: []
retrieval: {top_k: 4, require_scope_match: true}
env: {hardware: [910C], cann: '8.0', framework: vllm-ascend, model_families: ['*']}
slots:
  - slot_id: slot0
    cards: [0, 1, 2, 3]
    container: perf
    ports: [8000, 8003]
    workdir: /work/s0
  - slot_id: slot1
    cards: [4, 5, 6, 7]
    container: perf
    ports: [8010, 8013]
    workdir: /work/s1
baseline_npu_minutes: 60
vault_budget: {full_v1: 1, mid_v1: 1}
strategy: {max_active_trials: 1, generators: [vllm]}
"""
        self.assertEqual(Y.loads(text), F.base_contract())
        self.assertEqual(Y.loads(util.dump(F.base_contract())), F.base_contract())


if __name__ == "__main__":
    unittest.main()
