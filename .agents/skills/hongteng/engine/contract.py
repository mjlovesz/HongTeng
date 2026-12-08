"""契约的校验与读取。契约是人批准的文件，批准后整份文件算哈希冻结。"""
import hashlib

from engine import yamllite


class ContractError(Exception):
    def __init__(self, violations):
        super().__init__("；".join(violations))
        self.violations = list(violations)


BOUNDARY_TYPES = ("params", "code", "operators", "quant", "speculative")
LEVELS = ("supervised", "autonomous")
ADAPTERS = ("raw_per_request", "legacy_metrics")


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def validate(c) -> list:
    """返回问题清单，空列表表示合格。"""
    e = []

    def need(d, keys, name):
        if not isinstance(d, dict):
            e.append(name + " 要是映射")
            return False
        for k in keys:
            if k not in d:
                e.append("%s 缺少 %s" % (name, k))
        return True

    if not need(c, ["contract_id", "version", "approved_by", "goal", "workload", "boundary",
                    "gates", "budget", "stop", "autonomy", "slots", "metrics", "sealed_payloads", "adapter"],
               "契约"):
        return e
    if c["approved_by"] != "human":
        e.append("approved_by 必须是 human，由 approve-contract 命令写入")
    if not _num(c["version"]) or c["version"] < 1:
        e.append("version 要是正整数")

    metrics = c["metrics"]
    if not isinstance(metrics, dict) or not metrics:
        e.append("metrics 要是非空映射")
    else:
        for m, spec in metrics.items():
            if not isinstance(spec, dict) or spec.get("direction") not in ("lower", "higher"):
                e.append("指标 %s 要写 direction: lower 或 higher" % m)
    g = c["goal"]
    if need(g, ["primary", "sla"], "goal"):
        if g["primary"] not in metrics:
            e.append("goal.primary 不在 metrics 里")
        for m in g["sla"]:
            if m not in metrics:
                e.append("goal.sla 的 %s 不在 metrics 里" % m)
        for m in g.get("targets", {}):
            if m not in metrics:
                e.append("goal.targets 的 %s 不在 metrics 里" % m)

    w = c["workload"]
    if need(w, ["input_len", "hit_rate_window", "concurrency_points", "cards", "warmup_requests",
                "repeats_formal"], "workload"):
        hr = w["hit_rate_window"]
        if not (isinstance(hr, list) and len(hr) == 2 and _num(hr[0]) and _num(hr[1]) and 0 <= hr[0] < hr[1] <= 1):
            e.append("hit_rate_window 要是 [下限, 上限]，取值 0 到 1")
        pts = w["concurrency_points"]
        if not (isinstance(pts, list) and pts and all(_num(p) and p >= 1 for p in pts)):
            e.append("concurrency_points 要是非空的并发点列表")
        elif 1 not in pts:
            e.append("concurrency_points 必含并发 1")
        if not (_num(w["cards"]) and w["cards"] >= 1):
            e.append("workload.cards 要指明占用卡数")
        if not (_num(w["repeats_formal"]) and w["repeats_formal"] >= 3):
            e.append("repeats_formal 至少 3")
        if not _num(w["warmup_requests"]):
            e.append("warmup_requests 要是数字")

    b = c["boundary"]
    if need(b, list(BOUNDARY_TYPES), "boundary"):
        for k in BOUNDARY_TYPES:
            if not isinstance(b.get(k), bool):
                e.append("boundary.%s 要是 true 或 false" % k)

    if c.get("accuracy") is not None:
        a = c["accuracy"]
        if need(a, ["small_set", "full_set"], "accuracy"):
            if need(a["small_set"], ["name", "max_drop_items"], "accuracy.small_set"):
                if not (_num(a["small_set"]["max_drop_items"]) and a["small_set"]["max_drop_items"] >= 0):
                    e.append("accuracy.small_set.max_drop_items 要是非负数")
            if not isinstance(a["full_set"], str):
                e.append("accuracy.full_set 要写密封载荷名")
            if "mid_set" in a and not isinstance(a["mid_set"], str):
                e.append("accuracy.mid_set 要写密封载荷名")
            for name in [a["full_set"]] + ([a["mid_set"]] if a.get("mid_set") else []):
                if name not in c["sealed_payloads"]:
                    e.append("密封载荷 %s 要列进 sealed_payloads" % name)

    gt = c["gates"]
    if need(gt, ["error_rate_max", "repeats_min"], "gates"):
        if not (_num(gt["error_rate_max"]) and 0 <= gt["error_rate_max"] < 1):
            e.append("gates.error_rate_max 要是 0 到 1 之间的数")
        if not (isinstance(gt["repeats_min"], int) and gt["repeats_min"] >= 3):
            e.append("gates.repeats_min 至少 3")

    bu = c["budget"]
    if need(bu, ["npu_minutes", "wall_clock_hours"], "budget"):
        if not (_num(bu["npu_minutes"]) and bu["npu_minutes"] > 0):
            e.append("budget.npu_minutes 要是正数")
        if not (_num(bu["wall_clock_hours"]) and bu["wall_clock_hours"] > 0):
            e.append("budget.wall_clock_hours 要是正数")

    st = c["stop"]
    if need(st, ["no_gain_trials", "empty_rounds"], "stop"):
        for k in ("no_gain_trials", "empty_rounds"):
            if not (isinstance(st[k], int) and st[k] >= 1):
                e.append("stop.%s 要是正整数" % k)

    au = c["autonomy"]
    if need(au, ["level", "mandatory_stops"], "autonomy"):
        if au["level"] not in LEVELS:
            e.append("autonomy.level 只能是 " + " 或 ".join(LEVELS))

    if c["adapter"] not in ADAPTERS:
        e.append("adapter 只能是 " + " 或 ".join(ADAPTERS))
    if not isinstance(c["sealed_payloads"], list):
        e.append("sealed_payloads 要是列表")
    if not (isinstance(c["authorized"], list) if "authorized" in c else True):
        e.append("authorized 要是列表")

    base = c.get("baseline")
    if base is not None and not isinstance(base, dict):
        e.append("baseline 要是映射")
    elif isinstance(base, dict):
        if set(base) - {"launch", "env"}:
            e.append("baseline 只能写 launch 和 env")
        for k in ("launch", "env"):
            v = base.get(k)
            if v is not None and (not isinstance(v, dict) or not v
                                  or not all(isinstance(x, (str, int, float, bool)) for x in v.values())):
                e.append("baseline.%s 要是非空映射：参数名或变量名写到取值" % k)

    if isinstance(c.get("slots"), list):
        e += _validate_slots(c["slots"])
    elif "slots" in c:
        e.append("slots 要是卡槽列表")  # 缺 slots 的错误 need() 已经记过
    return e


def _validate_slots(slots) -> list:
    e = []
    if not (isinstance(slots, list) and slots):
        return ["slots 至少要有一个卡槽"]
    seen_cards, seen_ports, seen_ids, seen_cpus = set(), [], set(), {}
    for s in slots:
        if not isinstance(s, dict) or not all(k in s for k in ("slot_id", "cards", "container", "ports")):
            e.append("每个卡槽要写 slot_id、cards、container、ports")
            continue
        if s["slot_id"] in seen_ids:
            e.append("卡槽 %s 重复" % s["slot_id"])
        seen_ids.add(s["slot_id"])
        cards = s["cards"]
        if not (isinstance(cards, list) and cards and all(isinstance(x, int) for x in cards)):
            e.append("卡槽 %s 的 cards 要是非空的卡号列表" % s["slot_id"])
            continue
        if seen_cards & set(cards):
            e.append("卡槽 %s 和别的卡槽用了同一张卡" % s["slot_id"])
        seen_cards |= set(cards)
        lo, hi = s["ports"]
        if not (_num(lo) and _num(hi) and lo <= hi):
            e.append("卡槽 %s 的 ports 要是 [起, 止]" % s["slot_id"])
            continue
        for plo, phi in seen_ports:
            if lo <= phi and plo <= hi:
                e.append("卡槽 %s 的端口段和别的卡槽重叠" % s["slot_id"])
        seen_ports.append((lo, hi))
        cpus = s.get("cpus")  # 可选：这个卡槽绑定的 CPU 核。写了就不能和别的卡槽重叠
        if cpus is None:
            continue
        if not (isinstance(cpus, list) and cpus and all(isinstance(x, int) and x >= 0 for x in cpus)):
            e.append("卡槽 %s 的 cpus 要是非空的 CPU 核号列表" % s["slot_id"])
            continue
        for core in cpus:
            if core in seen_cpus:
                e.append("卡槽 %s 和卡槽 %s 用了同一个 CPU 核 %d" % (s["slot_id"], seen_cpus[core], core))
            seen_cpus.setdefault(core, s["slot_id"])
    return e


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read(path):
    """返回（契约对象，文件哈希）。"""
    text = path.read_text(encoding="utf-8")
    obj = yamllite.loads(text)
    if not isinstance(obj, dict):
        raise ContractError(["契约顶层要是映射"])
    return obj, sha256_text(text)
