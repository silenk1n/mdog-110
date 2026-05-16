from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class StepResult:
    symbol: str
    new_status: str
    transition: str | None
    entry_price: float | None
    signal_type: str | None


class SignalStateMachine:
    def __init__(self, thresholds: dict):
        self._t = thresholds
        self._states: dict[str, dict] = {}

    def restore(self, symbol: str, status: str, entry_price: float | None,
                started_at: datetime | None, signal_type: str | None,
                low_risk_count: int = 0):
        self._states[symbol] = {
            'status': status,
            'entry_price': entry_price,
            'started_at': started_at,
            'low_risk_count': low_risk_count,
            'weak_count': 0,
            'pullback_count': 0,
            'retired_at': None,
            'signal_type': signal_type,
        }

    def step(self, symbol: str, opportunity: float, sbr: float, ctl: float,
             price: float, ts: datetime) -> StepResult:
        st = self._states.setdefault(symbol, {
            'status': 'idle', 'entry_price': None, 'started_at': None,
            'low_risk_count': 0, 'weak_count': 0, 'pullback_count': 0, 'retired_at': None,
            'signal_type': None,
        })
        prev = st['status']
        cooldown = timedelta(minutes=self._t.get('retired_cooldown_minutes', 60))
        if prev == 'retired':
            if st.get('retired_at') and ts - st['retired_at'] < cooldown:
                return StepResult(symbol, 'retired', None, None, st['signal_type'])
            st.update({
                'status': 'idle', 'entry_price': None, 'started_at': None,
                'low_risk_count': 0, 'weak_count': 0, 'pullback_count': 0, 'retired_at': None,
                'signal_type': None,
            })
            prev = 'idle'

        if st['started_at'] and (ts - st['started_at']) > timedelta(hours=self._t['signal_max_age_hours']):
            st['status'] = 'retired'
            st['retired_at'] = ts
            return StepResult(symbol, 'retired', f"{prev}->retired", None, st['signal_type'])

        if prev == 'idle':
            if opportunity >= self._t['idle_to_watching_opp'] or sbr >= 50 or ctl >= 50:
                st['status'] = 'watching'
                st['started_at'] = ts
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'watching', 'idle->watching', None, None)

        elif prev == 'watching':
            if sbr >= self._t['watching_to_risk_sbr'] or ctl >= self._t['watching_to_risk_ctl']:
                st['status'] = 'risk_alert'
                st['entry_price'] = price
                st['signal_type'] = 'hidden_short' if sbr >= self._t['watching_to_risk_sbr'] else 'control_risk'
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'risk_alert', 'watching->risk_alert', price, st['signal_type'])
            if (opportunity >= self._t['watching_to_candidate_opp']
                    and ctl < self._t['watching_to_candidate_ctl_max']):
                st['status'] = 'candidate'
                st['entry_price'] = price
                st['signal_type'] = 'opportunity'
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'candidate', 'watching->candidate', price, 'opportunity')

        elif prev == 'candidate':
            entry = st['entry_price']
            if entry and (price - entry) / entry * 100 >= self._t['candidate_to_launched_pct']:
                st['status'] = 'launched'
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'launched', 'candidate->launched', None, st['signal_type'])
            if max(opportunity, sbr, ctl) >= self._t['candidate_to_risk_any'] and (sbr > 60 or ctl > 60):
                st['status'] = 'risk_alert'
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'risk_alert', 'candidate->risk_alert', None, st['signal_type'])

        elif prev == 'launched':
            entry = st['entry_price']
            weak = entry and price <= entry and opportunity < self._t['idle_to_watching_opp']
            if weak:
                st['weak_count'] += 1
            else:
                st['weak_count'] = 0
            if st['weak_count'] >= self._t.get('launched_weak_bars', 6):
                st['status'] = 'pullback_watch'
                st['pullback_count'] = 0
                return StepResult(symbol, 'pullback_watch', 'launched->pullback_watch',
                                  st['entry_price'], st['signal_type'])

        elif prev == 'pullback_watch':
            entry = st['entry_price']
            if max(opportunity, sbr, ctl) >= self._t['candidate_to_risk_any'] and (sbr > 60 or ctl > 60):
                st['status'] = 'risk_alert'
                st['pullback_count'] = 0
                return StepResult(symbol, 'risk_alert', 'pullback_watch->risk_alert',
                                  None, st['signal_type'])
            if (entry and price >= entry
                    and opportunity >= self._t['idle_to_watching_opp']
                    and ctl < self._t['watching_to_candidate_ctl_max']):
                st['status'] = 'candidate'
                st['weak_count'] = 0
                st['pullback_count'] = 0
                return StepResult(symbol, 'candidate', 'pullback_watch->candidate',
                                  entry, st['signal_type'])
            st['pullback_count'] += 1
            if st['pullback_count'] >= self._t.get('pullback_watch_bars', 24):
                st['status'] = 'retired'
                st['retired_at'] = ts
                return StepResult(symbol, 'retired', 'pullback_watch->retired',
                                  None, st['signal_type'])

        elif prev == 'risk_alert':
            if max(sbr, ctl) < 40:
                st['low_risk_count'] += 1
                if st['low_risk_count'] >= self._t['risk_cooldown_bars']:
                    st['status'] = 'retired'
                    st['retired_at'] = ts
                    return StepResult(symbol, 'retired', 'risk_alert->retired', None, st['signal_type'])
            else:
                st['low_risk_count'] = 0

        return StepResult(symbol, st['status'], None, st['entry_price'], st['signal_type'])

    def get_low_risk_count(self, symbol: str) -> int:
        return self._states.get(symbol, {}).get('low_risk_count', 0)
