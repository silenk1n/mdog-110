from telegram_bot.policy import classify_push, push_text


TELEGRAM_CFG = {
    "min_candidate_opportunity": 70,
    "candidate_max_short_build_risk": 60,
    "candidate_max_control_risk": 60,
    "min_short_risk": 60,
    "min_control_risk": 60,
}


def test_policy_classifies_strict_long_candidate():
    decision = classify_push(
        {
            "opportunity": 75.5,
            "short_build_risk": 22.0,
            "control_risk": 44.0,
        },
        "watching->candidate",
        TELEGRAM_CFG,
    )

    assert decision.eligible is True
    assert decision.kind == "candidate"
    assert decision.direction == "做多候选"
    assert push_text(decision) == "会推 做多候选"


def test_policy_filters_weak_candidate_with_reason():
    decision = classify_push(
        {
            "opportunity": 66.0,
            "short_build_risk": 15.0,
            "control_risk": 40.0,
        },
        "watching->candidate",
        TELEGRAM_CFG,
    )

    assert decision.eligible is False
    assert decision.kind == "candidate"
    assert decision.reason == "机会不足"
    assert push_text(decision) == "过滤 机会不足"


def test_policy_classifies_risk_escalation():
    decision = classify_push(
        {
            "opportunity": 20.0,
            "short_build_risk": 18.0,
            "control_risk": 65.5,
        },
        "candidate->risk_alert",
        TELEGRAM_CFG,
    )

    assert decision.eligible is True
    assert decision.kind == "risk"
    assert decision.direction == "风险/偏做空观察"


def test_policy_risk_threshold_defaults_follow_candidate_minimum():
    decision = classify_push(
        {
            "opportunity": 20.0,
            "short_build_risk": 18.0,
            "control_risk": 65.5,
        },
        "candidate->risk_alert",
        {"min_candidate_opportunity": 60},
    )

    assert decision.eligible is True
    assert decision.kind == "risk"
