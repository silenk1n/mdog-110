def calc_position_safety(short_build_risk: float, control_risk: float) -> float:
    return round(max(0.0, 100.0 - 0.5 * short_build_risk - 0.5 * control_risk), 1)
