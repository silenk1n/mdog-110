from datetime import datetime, timezone, timedelta
from scorer.state_machine import SignalStateMachine

THRESHOLDS = {
    'idle_to_watching_opp': 40, 'watching_to_candidate_opp': 60,
    'watching_to_candidate_ctl_max': 70, 'watching_to_risk_sbr': 70,
    'watching_to_risk_ctl': 80, 'candidate_to_launched_pct': 3.0,
    'candidate_to_risk_any': 75, 'risk_cooldown_bars': 6,
    'signal_max_age_hours': 24, 'launched_weak_bars': 3,
    'pullback_watch_bars': 24, 'retired_cooldown_minutes': 60,
}


def test_idle_to_watching():
    sm = SignalStateMachine(THRESHOLDS)
    out = sm.step('XAIUSDT', opportunity=45, sbr=20, ctl=20,
                  price=1.0, ts=datetime.now(timezone.utc))
    assert out.new_status == 'watching'
    assert out.transition is not None


def test_watching_to_candidate():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    out = sm.step('XAIUSDT', opportunity=65, sbr=20, ctl=20,
                  price=1.0, ts=ts + timedelta(minutes=5))
    assert out.new_status == 'candidate'
    assert out.entry_price == 1.0


def test_candidate_to_launched():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    sm.step('XAIUSDT', 65, 20, 20, 1.0, ts + timedelta(minutes=5))
    out = sm.step('XAIUSDT', 65, 20, 20, 1.04,
                  ts + timedelta(minutes=10))
    assert out.new_status == 'launched'


def test_watching_to_risk_alert():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    out = sm.step('XAIUSDT', opportunity=45, sbr=75, ctl=20,
                  price=1.0, ts=ts + timedelta(minutes=5))
    assert out.new_status == 'risk_alert'


def test_max_age_retire():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    out = sm.step('XAIUSDT', 50, 20, 20, 1.0, ts + timedelta(hours=25))
    assert out.new_status == 'retired'


def test_launched_does_not_retire_on_single_entry_retest():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    sm.step('XAIUSDT', 65, 20, 20, 1.0, ts + timedelta(minutes=5))
    sm.step('XAIUSDT', 65, 20, 20, 1.04, ts + timedelta(minutes=10))
    out = sm.step('XAIUSDT', 35, 20, 20, 0.99, ts + timedelta(minutes=15))
    assert out.new_status == 'launched'
    assert out.transition is None


def test_launched_enters_pullback_watch_after_consecutive_weak_bars():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    sm.step('XAIUSDT', 65, 20, 20, 1.0, ts + timedelta(minutes=5))
    sm.step('XAIUSDT', 65, 20, 20, 1.04, ts + timedelta(minutes=10))
    sm.step('XAIUSDT', 35, 20, 20, 0.99, ts + timedelta(minutes=15))
    sm.step('XAIUSDT', 35, 20, 20, 0.98, ts + timedelta(minutes=20))
    out = sm.step('XAIUSDT', 35, 20, 20, 0.97, ts + timedelta(minutes=25))
    assert out.new_status == 'pullback_watch'
    assert out.transition == 'launched->pullback_watch'


def test_pullback_watch_recovers_to_candidate_on_reclaim():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    sm.step('XAIUSDT', 65, 20, 20, 1.0, ts + timedelta(minutes=5))
    sm.step('XAIUSDT', 65, 20, 20, 1.04, ts + timedelta(minutes=10))
    sm.step('XAIUSDT', 35, 20, 20, 0.99, ts + timedelta(minutes=15))
    sm.step('XAIUSDT', 35, 20, 20, 0.98, ts + timedelta(minutes=20))
    sm.step('XAIUSDT', 35, 20, 20, 0.97, ts + timedelta(minutes=25))
    out = sm.step('XAIUSDT', 55, 20, 45, 1.01, ts + timedelta(minutes=30))
    assert out.new_status == 'candidate'
    assert out.transition == 'pullback_watch->candidate'
    assert out.entry_price == 1.0


def test_pullback_watch_retires_after_observation_window():
    thresholds = {**THRESHOLDS, 'pullback_watch_bars': 2}
    sm = SignalStateMachine(thresholds)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    sm.step('XAIUSDT', 65, 20, 20, 1.0, ts + timedelta(minutes=5))
    sm.step('XAIUSDT', 65, 20, 20, 1.04, ts + timedelta(minutes=10))
    sm.step('XAIUSDT', 35, 20, 20, 0.99, ts + timedelta(minutes=15))
    sm.step('XAIUSDT', 35, 20, 20, 0.98, ts + timedelta(minutes=20))
    sm.step('XAIUSDT', 35, 20, 20, 0.97, ts + timedelta(minutes=25))
    still_watch = sm.step('XAIUSDT', 35, 20, 45, 0.98, ts + timedelta(minutes=30))
    out = sm.step('XAIUSDT', 35, 20, 45, 0.99, ts + timedelta(minutes=35))
    assert still_watch.new_status == 'pullback_watch'
    assert out.new_status == 'retired'
    assert out.transition == 'pullback_watch->retired'


def test_retired_symbol_can_reenter_after_cooldown():
    sm = SignalStateMachine(THRESHOLDS)
    ts = datetime.now(timezone.utc)
    sm.step('XAIUSDT', 45, 20, 20, 1.0, ts)
    out = sm.step('XAIUSDT', 70, 20, 20, 1.1, ts + timedelta(hours=25))
    assert out.new_status == 'retired'
    blocked = sm.step('XAIUSDT', 70, 20, 20, 1.1, ts + timedelta(hours=25, minutes=30))
    assert blocked.new_status == 'retired'
    reentered = sm.step('XAIUSDT', 70, 20, 20, 1.1, ts + timedelta(hours=26, minutes=1))
    assert reentered.new_status == 'watching'
