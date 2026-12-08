"""门禁的读取部分：只读原始文件，不信 agent 抄写的数。

适配器：
  raw_per_request  生产用。原始文件里是逐请求的时延，评分器自己算中位数，样本数必须等于发出请求数。
  legacy_metrics   回放旧报告用。原始文件里只有逐轮的统计值，比生产用弱，审计会标出来。
"""
import json
from pathlib import Path

from engine import util


class RawError(Exception):
    pass


REQUIRED_STEPS = ["check_env", "warmup", "correctness", "formal", "sweep", "cleanup"]
OPTIONAL_STEPS = ["small_set", "prof"]
RAW_KEYS = ("requests", "errors", "input_len", "hits", "queries", "duration_s", "ttft_ms", "tpot_ms",
            "output_tokens")


def read_round(trial_dir, rec, cards: int, adapter: str) -> dict:
    if not isinstance(rec, dict) or not rec.get("file"):
        raise RawError("轮次记录缺 file")
    p = Path(trial_dir) / rec["file"]
    if not p.is_file():
        raise RawError("原始文件不存在：" + str(rec["file"]))
    if util.sha256_file(p) != rec.get("sha256"):
        raise RawError("原始文件和登记的哈希不一致：%s（文件在登记后被改过）" % rec["file"])
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        raise RawError("原始文件不是合法 JSON：" + str(rec["file"]))
    if not isinstance(raw, dict):
        raise RawError("原始文件顶层要是映射：" + str(rec["file"]))
    if adapter == "raw_per_request":
        for k in RAW_KEYS:
            if k not in raw:
                raise RawError("原始文件缺字段 %s：%s" % (k, rec["file"]))
        req, err = raw["requests"], raw["errors"]
        if not (isinstance(req, int) and req > 0 and isinstance(err, int) and 0 <= err <= req):
            raise RawError("requests / errors 不是合法的数：" + rec["file"])
        if not isinstance(raw["ttft_ms"], list) or len(raw["ttft_ms"]) != req:
            raise RawError("%s：TTFT 样本数 %s != 发出请求数 %s，有请求没留下样本" % (
                rec["file"], len(raw["ttft_ms"]) if isinstance(raw["ttft_ms"], list) else "?", req))
        if not isinstance(raw["tpot_ms"], list) or len(raw["tpot_ms"]) != req - err:
            raise RawError("%s：TPOT 样本数和成功请求数不一致" % rec["file"])
        if not (_positive(raw["duration_s"]) and _positive(raw["queries"]) and _positive(raw["output_tokens"])):
            raise RawError("%s：duration_s、queries、output_tokens 要是正数" % rec["file"])
        ok = req - err
        metrics = {"ttft_ms": util.median(raw["ttft_ms"]),
                   "qps_per_card": ok / raw["duration_s"] / cards,
                   "throughput_tok_s": raw["output_tokens"] / raw["duration_s"]}
        if ok:
            metrics["tpot_ms"] = util.median(raw["tpot_ms"])
        metrics.update(raw.get("extra", {}))
    elif adapter == "legacy_metrics":
        if not isinstance(raw.get("metrics"), dict):
            raise RawError("原始文件缺 metrics：" + rec["file"])
        metrics = dict(raw["metrics"])
    else:
        raise RawError("未知的适配器：" + str(adapter))
    return {"requests": raw.get("requests"), "errors": raw.get("errors"), "input_len": raw.get("input_len"),
            "hits": raw.get("hits"), "queries": raw.get("queries"), "metrics": metrics}


def _positive(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0


def step_errors(run) -> list:
    """运行步骤必须按固定顺序出现且都成功。缺正确性记录的运行无效。"""
    steps = run.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["没有记录运行步骤"]
    names = [s.get("name") if isinstance(s, dict) else None for s in steps]
    errs, last = [], -1
    for req in REQUIRED_STEPS:
        if req not in names:
            errs.append("缺步骤 " + req)
            continue
        i = names.index(req)
        if i < last:
            errs.append("步骤 %s 顺序不对" % req)
        last = i
    for s in steps:
        if not isinstance(s, dict):
            errs.append("步骤记录不是映射")
            continue
        if s.get("name") not in REQUIRED_STEPS + OPTIONAL_STEPS:
            errs.append("未知步骤 %s" % s.get("name"))
        elif s.get("ok") is not True:
            errs.append("步骤 %s 没有成功" % s.get("name"))
    return errs
