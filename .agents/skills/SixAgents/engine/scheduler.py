"""卡槽租约与机时账本。未获批租约的试次不能上机。

约束：
  - 一个卡槽同一时间只有一个租约。
  - 同一容器同一时间只允许一个槽开 host prof；开 host prof 的槽不和正式测量共容器。
  - 余额不够或墙钟放不下时不出租约。
  - 机时只算实际占卡时间，运行结束才记账。
"""
from engine import util


def budget_state(ctx) -> dict:
    reg = ctx.reg
    approved = reg.one("SELECT COALESCE(SUM(delta), 0) AS s FROM budget")["s"]
    used = reg.one("SELECT COALESCE(SUM(npu_minutes), 0) AS s FROM runs")["s"]
    return {"approved_minutes": approved, "used_minutes": used, "remaining_minutes": approved - used}


def active_leases(reg):
    return reg.all("SELECT * FROM leases WHERE status='active'")


def try_lease(ctx, trial, needs) -> tuple:
    """试着给试次出租约。返回（租约行或 None，拒绝原因或 None）。"""
    reg, c = ctx.reg, ctx.contract
    cards, minutes = int(needs.get("cards", c["workload"]["cards"])), float(needs.get("npu_minutes", 0))
    hostprof = bool(needs.get("hostprof"))
    if minutes <= 0:
        return None, "试次没有申请机时上限"
    busy = {l["slot_id"] for l in active_leases(reg)}
    hp_containers = {l["slot_id"] for l in active_leases(reg) if l["hostprof"]}
    hp_container_names = set()
    for sid in hp_containers:
        for s in c["slots"]:
            if s["slot_id"] == sid:
                hp_container_names.add(s["container"])
    reason = "no_free_slot"
    for s in c["slots"]:
        if s["slot_id"] in busy:
            continue
        if len(s["cards"]) != cards:
            continue
        if s["container"] in hp_container_names:
            reason = "hostprof_in_container"
            continue
        remaining = budget_state(ctx)["remaining_minutes"]
        if remaining < minutes:
            return None, "budget"
        start = reg.meta_get("start_at")
        if start:
            limit = c["budget"]["wall_clock_hours"] * 60
            if util.minutes_between(start, util.now()) + minutes > limit:
                return None, "wall_clock"
        lease_id = reg.next_id("l")
        reg.run("INSERT INTO leases(lease_id, trial_id, slot_id, status, granted_at, approved_minutes,"
                " npu_minutes, hostprof, harness) VALUES(?,?,?,'active',?,?,0,?,?)",
                lease_id, trial["trial_id"], s["slot_id"], util.now(), minutes, int(hostprof), ctx.harness)
        reg.log("engine", "lease_granted", trial["trial_id"], {"lease_id": lease_id, "slot_id": s["slot_id"],
                                                              "approved_minutes": minutes, "hostprof": hostprof})
        return reg.one("SELECT * FROM leases WHERE lease_id=?", lease_id), None
    return None, reason


def release(ctx, lease_id, minutes):
    """运行结束：按实际占用记账并释放。"""
    ctx.reg.run("UPDATE leases SET status='released', released_at=?, npu_minutes=? WHERE lease_id=?",
                util.now(), minutes, lease_id)


def discard(ctx, lease_id):
    """没跑就释放：不记账。"""
    ctx.reg.run("UPDATE leases SET status='released', released_at=?, npu_minutes=0 WHERE lease_id=?",
                util.now(), lease_id)
