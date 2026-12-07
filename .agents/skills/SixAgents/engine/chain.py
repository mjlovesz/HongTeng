"""交互链：主会话记录的传输。

引擎自己发出的任务、收回的回执、租约、评分、密封查询已经写在事件日志里，web 直接映射成链上的条目。
这张表只补引擎看不见的传输：用户的答复、派发的消息、子代理的进度、质检结论、叫停子代理、远端直连。

transmits 是追加表，不参与任何状态判断。key 有值就幂等，重跑同一条不会重复记。
at 是声明的发生时间，补记时可以早于 recorded_at；time_note 写清时间怎么来的（精确、推定、未记录）。
"""
import json
from pathlib import Path

from engine import util

FIELDS = ("key", "at", "time_note", "from", "to", "channel", "purpose", "payload", "result",
          "artifact", "stage", "task_id")
REQUIRED = ("from", "to", "purpose")
DEFAULT_CHANNEL = "消息"


def _clean(x):
    if x is None:
        return None
    s = str(x).strip()
    return s or None


def normalise(item) -> dict:
    """校验一条记录。时间必须带时区；from、to、purpose 不能空。"""
    if not isinstance(item, dict):
        raise ValueError("交互记录的每一条要是映射")
    out = {k: _clean(item.get(k)) for k in FIELDS}
    for k in REQUIRED:
        if not out[k]:
            raise ValueError("交互记录要有 from、to、purpose（缺 %s）" % k)
    if out["at"]:
        util.parse_time(out["at"])  # 不带时区就报错，免得时间混在一起
    out["channel"] = out["channel"] or DEFAULT_CHANNEL
    return out


def record(ctx, item, actor="operator") -> bool:
    """记一条。key 已经记过就跳过，返回 False。"""
    d = normalise(item)
    if d["key"] and ctx.reg.one("SELECT 1 FROM transmits WHERE key=?", d["key"]):
        return False
    ctx.reg.run(
        "INSERT INTO transmits(key, at, time_note, from_who, to_who, channel, purpose, payload, result,"
        " artifact, stage, task_id, actor, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        d["key"], d["at"] or util.now(), d["time_note"], d["from"], d["to"], d["channel"], d["purpose"],
        d["payload"], d["result"], d["artifact"], d["stage"], d["task_id"], actor, util.now())
    return True


def record_many(ctx, items, actor="operator") -> dict:
    """批量记。任何一条不合格就整批不写，避免写一半。"""
    if not isinstance(items, list):
        raise ValueError("批量文件要是 JSON 列表")
    clean = [normalise(x) for x in items]  # 先全部校验
    added, skipped = 0, []
    for d in clean:
        if d["key"] and ctx.reg.one("SELECT 1 FROM transmits WHERE key=?", d["key"]):
            skipped.append(d["key"])
            continue
        if record(ctx, d, actor):
            added += 1
    return {"added": added, "skipped": skipped}


def load_batch(path) -> list:
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(obj, list):
        raise ValueError("批量文件要是 JSON 列表")
    return obj


def manual(ctx) -> list:
    """主会话记录的条目，按录入顺序。"""
    return [dict(r) for r in ctx.reg.all("SELECT * FROM transmits ORDER BY seq")]
