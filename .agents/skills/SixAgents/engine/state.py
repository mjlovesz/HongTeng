"""合法的状态跳转表。表里没有的跳转一律拒绝，理由写在返回的清单里。

试次（baseline 与 normal 各一张表）：
    baseline: queued → leased → running → scored → archived
              running → invalid（门禁不过）→ queued（重测）或 closed
    normal:   queued → planned → prepared → leased → running → scored → archived
              prepared → deferred（等卡或机时）→ queued 或 leased
              running → invalid → prepared（卡和实现不变，直接重测）或 closed
              planned → queued（审卡打回）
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
        "leased": {"running", "queued"},
        "running": {"scored", "invalid"},
        "invalid": {"prepared", "closed"},
        "scored": {"archived"},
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

ACTIVE_TRIAL_STATUSES = ("queued", "planned", "prepared", "deferred", "leased", "running", "scored", "invalid")


def transitions_for(trial_row) -> dict:
    return TRIAL_TRANSITIONS[trial_row["kind"]]
