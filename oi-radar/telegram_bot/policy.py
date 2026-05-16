from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PushDecision:
    eligible: bool
    kind: str
    direction: str
    reason: str


def classify_push(row, transition: str, telegram_cfg: dict) -> PushDecision:
    if transition in ("watching->candidate", "pullback_watch->candidate"):
        return _classify_candidate(row, telegram_cfg)
    if transition in (
        "watching->risk_alert",
        "candidate->risk_alert",
        "pullback_watch->risk_alert",
    ):
        return _classify_risk(row, telegram_cfg)
    return PushDecision(False, "none", "-", "非推送状态")


def push_text(decision: PushDecision) -> str:
    if decision.eligible:
        return f"会推 {decision.direction}"
    return f"过滤 {decision.reason}"


def _classify_candidate(row, telegram_cfg: dict) -> PushDecision:
    opp = _num(row, "opportunity")
    sbr = _num(row, "short_build_risk")
    ctl = _num(row, "control_risk")
    min_opp = float(telegram_cfg.get("min_candidate_opportunity", 70))
    max_sbr = float(telegram_cfg.get("candidate_max_short_build_risk", 60))
    max_ctl = float(telegram_cfg.get("candidate_max_control_risk", 60))
    if opp < min_opp:
        return PushDecision(False, "candidate", "做多候选", "机会不足")
    if sbr >= max_sbr or ctl >= max_ctl:
        return PushDecision(False, "candidate", "做多候选", "风险过高")
    return PushDecision(True, "candidate", "做多候选", "达标")


def _classify_risk(row, telegram_cfg: dict) -> PushDecision:
    sbr = _num(row, "short_build_risk")
    ctl = _num(row, "control_risk")
    default_risk = float(telegram_cfg.get("min_candidate_opportunity", 70))
    min_sbr = float(telegram_cfg.get("min_short_risk", default_risk))
    min_ctl = float(telegram_cfg.get("min_control_risk", default_risk))
    if sbr >= min_sbr or ctl >= min_ctl:
        return PushDecision(True, "risk", "风险/偏做空观察", "达标")
    return PushDecision(False, "risk", "风险/偏做空观察", "风险不足")


def _num(row, key: str) -> float:
    try:
        value = row[key]
    except (KeyError, TypeError):
        value = 0
    return float(value or 0)
