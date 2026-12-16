"""Report proven Slack Socket Mode liveness to a supervising systemd service."""

import logging
import os
import socket
import time

logger = logging.getLogger(__name__)


class SlackHeartbeat:
    """Require successive pongs on one connection, even during reconnect storms."""

    def __init__(self):
        self.session = None
        self.pong = None

    def advanced(self, session) -> bool:
        # Bolt's built-in client records the echoed ping timestamp on each pong.
        # A new socket (even one with a successful initial ping) may die at once.
        pong = session.last_ping_pong_time if session is not None else None
        advanced = (
            session is self.session
            and self.pong is not None
            and pong is not None
            and pong != self.pong
            and session.is_active()
        )
        self.session, self.pong = session, pong
        return advanced


def run_socket_mode(handler) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address or not os.environ.get("WATCHDOG_USEC"):
        handler.start()
        return

    if address.startswith("@"):
        address = "\0" + address[1:]
    heartbeat = SlackHeartbeat()
    handler.connect()
    logger.info("Monitoring Slack pongs with systemd watchdog")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
        while True:
            if heartbeat.advanced(handler.client.current_session):
                notifier.sendto(b"WATCHDOG=1", address)
            time.sleep(2)
