def judge_hit(signal: dict, window: str,
              opportunity_pct: float = 8.0, risk_pct: float = -10.0,
              opportunity_early_pct: float = 6.0,
              opportunity_24h_full_pct: float = 12.0) -> str:
    if signal['signal_type'] == 'opportunity':
        full_pct = opportunity_24h_full_pct if window == '24h' else opportunity_pct
        if signal['max_return_pct'] >= full_pct:
            return f'{window}_full_hit'
        if signal['max_return_pct'] >= opportunity_early_pct:
            return f'{window}_early_hit'
        return f'{window}_miss'
    else:
        return f'{window}_hit' if signal['min_return_pct'] <= risk_pct else f'{window}_miss'
