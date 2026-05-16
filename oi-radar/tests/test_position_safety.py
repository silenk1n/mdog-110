from scorer.position_safety import calc_position_safety


def test_safe():
    assert calc_position_safety(10, 10) == 90.0


def test_high_risk():
    assert calc_position_safety(80, 80) == 20.0


def test_floor_at_zero():
    assert calc_position_safety(150, 150) == 0.0
