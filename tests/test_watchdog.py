from types import SimpleNamespace

from lunch_bot.watchdog import SlackHeartbeat


def test_short_lived_connections_cannot_keep_watchdog_alive():
    health = SlackHeartbeat()
    for timestamp in range(100):
        session = SimpleNamespace(last_ping_pong_time=timestamp, is_active=lambda: True)
        assert not health.advanced(session)
        assert not health.advanced(session)
        assert not health.advanced(None)


def test_idle_channel_needs_only_pongs_and_recovery_needs_fresh_evidence():
    health = SlackHeartbeat()
    session = SimpleNamespace(last_ping_pong_time=None, is_active=lambda: True)
    assert not health.advanced(session)
    session.last_ping_pong_time = 10
    assert not health.advanced(session)
    session.last_ping_pong_time = 20
    assert health.advanced(session)
    assert not health.advanced(session)
    session.is_active = lambda: False
    session.last_ping_pong_time = 30
    assert not health.advanced(session)
    replacement = SimpleNamespace(last_ping_pong_time=40, is_active=lambda: True)
    assert not health.advanced(replacement)
    replacement.last_ping_pong_time = 50
    assert health.advanced(replacement)
