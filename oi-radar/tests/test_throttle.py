import time
from telegram_bot.throttle import Throttle


def test_first_message_allowed():
    t = Throttle(min_interval=900, max_per_hour=20)
    assert t.should_send('XAIUSDT') is True


def test_same_symbol_throttled():
    t = Throttle(min_interval=1, max_per_hour=20)
    t.should_send('XAIUSDT')
    t.record('XAIUSDT')
    assert t.should_send('XAIUSDT') is False
    time.sleep(1.1)
    assert t.should_send('XAIUSDT') is True


def test_hourly_limit():
    t = Throttle(min_interval=0, max_per_hour=2)
    t.record('A')
    t.record('B')
    assert t.should_send('C') is False
