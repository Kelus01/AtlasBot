WARNING_RULE_IDS = frozenset({"1.2", "1.3", "1.9", "1.11"})
WARNING_THRESHOLD = 3
TIMEOUT_MINUTES_BY_SEVERITY = {
    "low": 15,
    "medium": 60,
    "high": 180,
}
BASE_AUTOMOD_TIMEOUT_MINUTES = frozenset(TIMEOUT_MINUTES_BY_SEVERITY.values())
AUTOMOD_TIMEOUT_MINUTES = frozenset({15, 30, 60, 120, 180})
MAX_AUTOMOD_TIMEOUT_MINUTES = 180


def moderation_actions_for_rules(rule_ids: set[str]) -> set[str]:
    actions = set()
    for rule_id in rule_ids:
        actions.add("warning" if rule_id in WARNING_RULE_IDS else "timeout")
    return actions


def scale_timeout_for_warnings(base_minutes: int, active_warnings: int) -> int:
    if base_minutes not in BASE_AUTOMOD_TIMEOUT_MINUTES or active_warnings < 0:
        raise ValueError("Invalid base timeout or active warning count.")
    return min(
        base_minutes * (2**active_warnings),
        MAX_AUTOMOD_TIMEOUT_MINUTES,
    )
