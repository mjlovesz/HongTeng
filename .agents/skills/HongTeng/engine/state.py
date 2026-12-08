"""合法的状态跳转表。表里没有的跳转一律拒绝，理由写在返回的清单里。

试次（baseline 与 normal 各一张表）：
    baseline: queued → leased → running → scored → archived
              running → invalid（门禁不过）→ queued（重测）或 closed
    normal:   queued → planned（提案自带实验卡，准入即冻结）→ prepared → leased → deployed → running
              → scored → summarized → archived
              planned → queued（Reviewer 微调：按意见改卡后再审）
              leased → invalid（部署失败）→ prepared（重测）或 closed
              running → invalid → prepared 或 closed
              prepared、deferred、leased、deployed、planned、queued → rejected（Reviewer 判定不能继续，或内环已停）
"""

TRIAL_TRANSITIONS = {
    "baseline": {
        "queued": {"leased", "rejected"},
        "leased": {"running", "queued"},
        "running": {"scored", "invalid"},
        "invalid": {"queued", "closed"},
        "scored": {"archived"},
    },
    "normal": {
        "queued": {"planned", "rejected"},
        "planned": {"queued", "prepared", "rejected"},
        "prepared": {"leased", "deferred", "rejected"},
        "deferred": {"queued", "leased", "rejected"},
        "leased": {"deployed", "invalid", "queued", "rejected"},
        "deployed": {"running", "rejected"},
        "running": {"scored", "invalid"},
        "invalid": {"prepared", "closed"},
        "scored": {"summarized"},
        "summarized": {"archived"},
    },
}

CANDIDATE_TRANSITIONS = {
    "proposed": {"admitted", "rejected"},
    "admitted": {"in_trial", "rejected"},
    "in_trial": {"archived", "rejected"},
}

EXPERIENCE_TRANSITIONS = {
    "pending": {"valid", "rejected"},
    "valid": {"invalidated", "superseded", "needs_review"},
    "needs_review": {"valid", "invalidated"},
}

PROPOSAL_TRANSITIONS = {
    "proposed": {"replayed", "revoked"},
    "replayed": {"approved", "revoked"},
    "approved": {"released_trial", "revoked"},
    "released_trial": {"validated", "revoked"},
}

# 还没归档、没关掉、没否决的试次：占着在途名额
ACTIVE_TRIAL_STATUSES = ("queued", "planned", "prepared", "deferred", "leased", "deployed", "running", "scored",
                         "summarized", "invalid")
# 在机器上占着卡或马上要占卡的试次：Reviewer 的进展跟踪只看这些
TRACKED_TRIAL_STATUSES = ("prepared", "leased", "deployed")


def transitions_for(trial_row) -> dict:
    return TRIAL_TRANSITIONS[trial_row["kind"]]
